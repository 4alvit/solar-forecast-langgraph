"""Tests for workflow module."""

import asyncio
import os
import ssl
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest

from solar_forecast.config import PanelConfig, SiteConfig
from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast
from solar_forecast.weather import WeatherForecast, WeatherHourly
from solar_forecast.workflow import (
    InverterControlHook,
    WorkflowState,
    build_forecast_workflow,
    enhance_forecast_node,
    fetch_history_node,
    fetch_weather_node,
    finalize_forecast_node,
    generate_forecast_node,
    inverter_control_hook_node,
    train_model_node,
)


def create_test_site():
    """Create a test site config."""
    panel = PanelConfig(
        name="Test Panel",
        panel_id="test-1",
        azimuth=180,
        tilt=35,
        capacity_kw=5.0,
        module_count=14,
        latitude=52.37,
        longitude=4.90,
    )
    return SiteConfig(
        site_name="test-site",
        latitude=52.37,
        longitude=4.90,
        panels=[panel],
    )


@pytest.mark.asyncio
async def test_fetch_weather_node():
    """Test weather fetch node."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1")

    # Mock the OpenMeteo client
    with patch("solar_forecast.workflow.OpenMeteoClient") as mock_client_class:
        mock_client = AsyncMock()
        mock_client_class.return_value = mock_client

        mock_forecast = AsyncMock()
        mock_forecast.hourly = []
        mock_client.fetch_forecast.return_value = mock_forecast

        result = await fetch_weather_node(state)

    assert result.weather_forecast == mock_forecast
    assert "fetch_weather" in result.completed_steps


@pytest.mark.asyncio
async def test_fetch_history_node_failure():
    """Test history fetch node handles failures gracefully."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1")

    with patch("solar_forecast.workflow.InverterMonitoringLoader") as mock_loader_class:
        mock_loader = AsyncMock()
        mock_loader_class.return_value = mock_loader
        mock_loader.fetch_generation.side_effect = Exception("Connection failed")

        result = await fetch_history_node(state)

    assert result.historical_data is None
    assert len(result.warnings) > 0
    assert "fetch_history" in result.completed_steps


@pytest.mark.asyncio
async def test_train_model_node_no_data():
    """Test train model node with no historical data."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1", historical_df=None)

    result = await train_model_node(state)

    assert len(result.warnings) > 0
    assert "train_model" in result.completed_steps


@pytest.mark.asyncio
async def test_generate_forecast_node_no_weather():
    """Test generate forecast node fails without weather."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1", weather_forecast=None)

    result = await generate_forecast_node(state)

    assert len(result.errors) > 0


@pytest.mark.asyncio
async def test_finalize_forecast_node():
    """Test finalize forecast node."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1")

    # Add a mock forecast
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast

    mock_forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=1,
        points=[
            ForecastPoint(
                timestamp=datetime.now(UTC),
                energy_wh=1000,
                power_w=1000,
                confidence_lower=800,
                confidence_upper=1200,
                method=ForecastMethod.ENSEMBLE,
            )
        ],
        method=ForecastMethod.ENSEMBLE,
    )
    state.base_forecast = mock_forecast

    result = await finalize_forecast_node(state)

    assert result.final_forecast == mock_forecast
    assert "finalize" in result.completed_steps


def test_build_workflow():
    """Test workflow graph builds correctly."""
    workflow = build_forecast_workflow()
    app = workflow.compile()

    assert app is not None
    # Check nodes exist
    graph = app.get_graph()
    nodes = list(graph.nodes.keys())
    assert "fetch_weather" in nodes
    assert "fetch_history" in nodes
    assert "train_model" in nodes
    assert "generate_forecast" in nodes
    assert "enhance_forecast" in nodes
    assert "inverter_control_hook" in nodes
    assert "finalize_forecast" in nodes


def test_inverter_control_hook_defaults():
    """Test inverter control hook defaults."""
    hook = InverterControlHook()

    assert hook.enabled is True
    assert hook.mqtt_broker == "localhost"
    assert hook.mqtt_port == 1883
    assert hook.site_id == "default"
    assert hook.pre_charge_threshold_wh == 6000
    assert hook.cloudy_horizon_hours == 24


@pytest.mark.asyncio
async def test_enhance_forecast_node_no_base():
    """Test enhance forecast node fails without base forecast."""
    site = create_test_site()
    state = WorkflowState(site_config=site, panel_id="test-1", base_forecast=None)

    result = await enhance_forecast_node(state)

    assert len(result.errors) > 0
    # Error is added but completed_steps only gets appended in try/except
    assert "current_step" in result.model_dump()


@pytest.mark.asyncio
async def test_enhance_forecast_node_with_base():
    """Test enhance forecast node with base forecast."""
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast

    site = create_test_site()

    mock_forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=1,
        points=[
            ForecastPoint(
                timestamp=datetime.now(UTC),
                energy_wh=1000,
                power_w=1000,
                confidence_lower=800,
                confidence_upper=1200,
                method=ForecastMethod.ENSEMBLE,
            )
        ],
        method=ForecastMethod.ENSEMBLE,
    )

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        base_forecast=mock_forecast,
        weather_forecast=create_mock_weather_forecast(),
        historical_df=None,
    )

    # Mock the enhance_with_llm function (imported from solar_forecast.model)
    with patch("solar_forecast.model.enhance_with_llm", new_callable=AsyncMock) as mock_enhance:
        mock_enhance.return_value = mock_forecast

        result = await enhance_forecast_node(state)

    assert result.enhanced_forecast is not None
    assert "enhance_forecast" in result.completed_steps


@pytest.mark.asyncio
async def test_inverter_control_hook_node_disabled():
    """Test inverter control hook node when disabled."""
    site = create_test_site()

    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast

    mock_forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=1,
        points=[
            ForecastPoint(
                timestamp=datetime.now(UTC),
                energy_wh=1000,
                power_w=1000,
                confidence_lower=800,
                confidence_upper=1200,
                method=ForecastMethod.ENSEMBLE,
            )
        ],
        method=ForecastMethod.ENSEMBLE,
    )

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(enabled=False)
        mock_hook_class.return_value = mock_hook

        with (
            patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
            patch(
                "solar_forecast.workflow._post_daily_forecast", new_callable=AsyncMock
            ) as mock_post,
        ):
            result = await inverter_control_hook_node(state)

    assert "inverter_control_hook" in result.completed_steps
    assert len(result.warnings) == 0  # No warning when disabled
    # The daily summary is telemetry, not control: a disabled hook still publishes.
    assert mock_post.call_count == 1
    mock_precharge.assert_not_called()


def _forecast_for_day(energy_wh: float, day: datetime) -> GenerationForecast:
    ts = day.replace(hour=12, minute=0, second=0, microsecond=0)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=24,
        points=[
            ForecastPoint(
                timestamp=ts,
                energy_wh=energy_wh,
                power_w=energy_wh,
                confidence_lower=0,
                confidence_upper=energy_wh,
                method=ForecastMethod.ENSEMBLE,
            )
        ],
        method=ForecastMethod.ENSEMBLE,
    )


def _fixed_now(utc_dt: datetime):
    """Patch workflow.datetime.now so now(UTC) returns utc_dt."""

    class _DatetimeProxy:
        def __getattr__(self, name):
            return getattr(datetime, name)

        def now(self, tz=None):
            if tz is None:
                return utc_dt.replace(tzinfo=None) if utc_dt.tzinfo else utc_dt
            return utc_dt.astimezone(tz) if utc_dt.tzinfo else utc_dt.replace(tzinfo=tz)

    return _DatetimeProxy()


@pytest.mark.asyncio
async def test_inverter_control_hook_node_triggers_precharge():
    """After 00:01 local, today < threshold triggers pre-charge."""
    site = create_test_site()
    # 2026-09-09 10:00 UTC == after 00:01 in panel TZ (UTC)
    fixed = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    mock_forecast = _forecast_for_day(1500, fixed)  # 1.5 kWh < 6.0

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(
            enabled=True,
            pre_charge_threshold_wh=6000,
            cloudy_horizon_hours=24,
            mqtt_broker="localhost",
            mqtt_port=1883,
            site_id="test-site",
        )
        mock_hook_class.return_value = mock_hook

        with (
            patch("solar_forecast.workflow.datetime", _fixed_now(fixed)),
            patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
            patch("solar_forecast.workflow._post_daily_forecast") as mock_post,
        ):
            mock_post.return_value = None
            result = await inverter_control_hook_node(state)

    assert "inverter_control_hook" in result.completed_steps
    assert len(result.warnings) > 0
    assert "pre-charge" in result.warnings[0].lower()
    assert mock_precharge.call_count == 1


@pytest.mark.asyncio
async def test_inverter_control_hook_no_trigger_before_0001():
    """Before 00:01 local, never trigger even if today forecast is low."""
    site = create_test_site()
    fixed = datetime(2026, 9, 9, 0, 0, 30, tzinfo=UTC)  # 00:00:30 < 00:01
    mock_forecast = _forecast_for_day(500, fixed)

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(
            enabled=True,
            pre_charge_threshold_wh=6000,
            mqtt_broker="localhost",
            mqtt_port=1883,
            site_id="test-site",
        )
        mock_hook_class.return_value = mock_hook

        with (
            patch("solar_forecast.workflow.datetime", _fixed_now(fixed)),
            patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
            patch("solar_forecast.workflow._post_daily_forecast"),
        ):
            result = await inverter_control_hook_node(state)

    pre_charge_warnings = [w for w in result.warnings if "pre-charge" in w.lower()]
    assert not pre_charge_warnings
    assert mock_precharge.call_count == 0


@pytest.mark.asyncio
async def test_inverter_control_hook_no_trigger_when_today_above_threshold():
    """After 00:01, today >= threshold does not trigger."""
    site = create_test_site()
    fixed = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    mock_forecast = _forecast_for_day(7000, fixed)  # 7.0 kWh >= 6.0

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(
            enabled=True,
            pre_charge_threshold_wh=6000,
            mqtt_broker="localhost",
            mqtt_port=1883,
            site_id="test-site",
        )
        mock_hook_class.return_value = mock_hook

        with (
            patch("solar_forecast.workflow.datetime", _fixed_now(fixed)),
            patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
            patch("solar_forecast.workflow._post_daily_forecast"),
        ):
            result = await inverter_control_hook_node(state)

    pre_charge_warnings = [w for w in result.warnings if "pre-charge" in w.lower()]
    assert not pre_charge_warnings
    assert mock_precharge.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("instant", "start_hour", "end_hour", "suppressed"),
    [
        ("2026-09-09T19:59:00+00:00", 22, 6, False),
        ("2026-09-09T20:00:00+00:00", 22, 6, True),
        ("2026-09-10T03:59:00+00:00", 22, 6, True),
        ("2026-09-10T04:00:00+00:00", 22, 6, False),
        ("2026-09-09T12:59:00+00:00", 15, 24, False),
        ("2026-09-09T13:00:00+00:00", 15, 24, True),
        ("2026-09-09T22:01:00+00:00", 15, 24, False),
        ("2026-01-09T21:00:00+00:00", 22, 6, True),
        ("2026-10-25T00:30:00+00:00", 22, 6, True),
        ("2026-10-25T01:30:00+00:00", 22, 6, True),
    ],
)
async def test_inverter_control_hook_tou_uses_panel_timezone(
    instant, start_hour, end_hour, suppressed
):
    """Tariff boundaries use panel time, including DST, even in a UTC container."""
    site = create_test_site()
    site.panels[0].timezone = "Europe/Amsterdam"
    fixed = datetime.fromisoformat(instant)
    mock_forecast = _forecast_for_day(1000, fixed.astimezone(ZoneInfo("Europe/Amsterdam")))

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(
            enabled=True,
            pre_charge_threshold_wh=6000,
            tou_start_hour=start_hour,
            tou_end_hour=end_hour,
            mqtt_broker="localhost",
            mqtt_port=1883,
            site_id="test-site",
        )
        mock_hook_class.return_value = mock_hook

        try:
            with (
                patch.dict(os.environ, {"TZ": "UTC"}),
                patch("solar_forecast.workflow.datetime", _fixed_now(fixed)),
                patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
                patch("solar_forecast.workflow._post_daily_forecast") as mock_post,
            ):
                time.tzset()
                result = await inverter_control_hook_node(state)
        finally:
            time.tzset()

    assert any("suppressed" in w.lower() for w in result.warnings) is suppressed
    if suppressed:
        mock_precharge.assert_not_awaited()
    else:
        mock_precharge.assert_awaited_once_with(
            mock_hook, 1000, fixed.astimezone(ZoneInfo("Europe/Amsterdam")).strftime("%Y-%m-%d")
        )
    mock_post.assert_awaited_once_with(mock_hook, mock_forecast, "Europe/Amsterdam")


@pytest.mark.asyncio
async def test_train_model_node_with_data():
    """Test train model node with historical data."""
    import pandas as pd

    site = create_test_site()

    # Create mock historical data
    hist_df = pd.DataFrame(
        {"energy_wh": [1000.0, 1500.0, 1200.0]},
        index=pd.to_datetime(
            [
                "2024-06-15T12:00:00+00:00",
                "2024-06-15T13:00:00+00:00",
                "2024-06-15T14:00:00+00:00",
            ],
            utc=True,
        ),
    )

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        historical_df=hist_df,
        weather_forecast=create_mock_weather_forecast(),
    )

    result = await train_model_node(state)

    assert "train_model" in result.completed_steps


def create_mock_weather_forecast():
    """Create a mock weather forecast for testing."""

    hourly = []
    base_time = datetime(2024, 6, 15, 12, 0, tzinfo=UTC)
    for i in range(3):
        dt = base_time + timedelta(hours=i)
        hourly.append(
            WeatherHourly(
                time=dt,
                temperature_2m=20.0,
                relative_humidity_2m=60,
                cloud_cover=20,
                cloud_cover_low=5,
                cloud_cover_mid=10,
                cloud_cover_high=5,
                shortwave_radiation=800.0,
                direct_radiation=600.0,
                diffuse_radiation=200.0,
                wind_speed_10m=3.0,
                wind_direction_10m=180,
                pressure_msl=1013.25,
            )
        )

    return WeatherForecast(
        latitude=52.37,
        longitude=4.90,
        elevation=0,
        timezone="UTC",
        hourly=hourly,
    )


@pytest.mark.asyncio
async def test_train_model_node_persists_trained_model():
    """Trained model must be stored on state for generate_forecast_node."""
    import pandas as pd

    site = create_test_site()

    base_time = datetime(2024, 6, 15, tzinfo=UTC)
    hourly = []
    for i in range(48):
        dt = base_time + timedelta(hours=i)
        hourly.append(
            WeatherHourly(
                time=dt,
                temperature_2m=20.0,
                relative_humidity_2m=60,
                cloud_cover=20,
                cloud_cover_low=5,
                cloud_cover_mid=10,
                cloud_cover_high=5,
                shortwave_radiation=800.0,
                direct_radiation=600.0,
                diffuse_radiation=200.0,
                wind_speed_10m=3.0,
                wind_direction_10m=180,
                pressure_msl=1013.25,
            )
        )
    weather = WeatherForecast(
        latitude=52.37,
        longitude=4.90,
        elevation=0,
        timezone="UTC",
        hourly=hourly,
    )

    hist_df = pd.DataFrame(
        {"energy_wh": [1000.0] * 48},
        index=pd.to_datetime([base_time + timedelta(hours=i) for i in range(48)], utc=True),
    )

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        historical_df=hist_df,
        weather_forecast=weather,
    )

    with patch("solar_forecast.workflow.OpenMeteoClient") as mock_client_cls:
        mock_client_cls.return_value.fetch_forecast = AsyncMock(return_value=weather)
        result = await train_model_node(state)

    assert "train_model" in result.completed_steps
    assert getattr(result, "_trained_model", None) is not None


@pytest.mark.asyncio
async def test_inverter_control_hook_ignores_other_day_points():
    """Points from other calendar days do not inflate/deflate today's total."""
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast

    site = create_test_site()
    fixed = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    # Today's 8 kWh meets the threshold; other-day energy is ignored.
    mock_forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=48,
        points=[
            ForecastPoint(
                timestamp=datetime(2026, 9, 8, 12, 0, tzinfo=UTC),
                energy_wh=500,
                power_w=500,
                confidence_lower=0,
                confidence_upper=500,
                method=ForecastMethod.ENSEMBLE,
            ),
            ForecastPoint(
                timestamp=datetime(2026, 9, 9, 12, 0, tzinfo=UTC),
                energy_wh=8000,
                power_w=8000,
                confidence_lower=0,
                confidence_upper=8000,
                method=ForecastMethod.ENSEMBLE,
            ),
        ],
        method=ForecastMethod.ENSEMBLE,
    )

    state = WorkflowState(
        site_config=site,
        panel_id="test-1",
        final_forecast=mock_forecast,
    )

    with patch("solar_forecast.workflow.InverterControlHook") as mock_hook_class:
        mock_hook = InverterControlHook(
            enabled=True,
            pre_charge_threshold_wh=6000,
            cloudy_horizon_hours=24,
            mqtt_broker="localhost",
            mqtt_port=1883,
            site_id="test-site",
        )
        mock_hook_class.return_value = mock_hook

        with (
            patch("solar_forecast.workflow.datetime", _fixed_now(fixed)),
            patch("solar_forecast.workflow._trigger_pre_charge") as mock_precharge,
            patch("solar_forecast.workflow._post_daily_forecast"),
        ):
            result = await inverter_control_hook_node(state)

    pre_charge_warnings = [w for w in result.warnings if "pre-charge" in w.lower()]
    assert not pre_charge_warnings
    assert mock_precharge.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("day_offset", [None, -1, 1])
async def test_precharge_requires_points_for_the_panel_local_day(day_offset):
    """Missing data must not become a zero-generation control request."""
    site = create_test_site()
    site.panels[0].timezone = "America/Los_Angeles"
    # UTC and the panel calendar day deliberately differ.
    now = datetime(2026, 9, 10, 1, 0, tzinfo=UTC)
    forecast = _forecast_for_day(0, datetime(2026, 9, 9, 19, 0, tzinfo=UTC))
    if day_offset is None:
        forecast.points = []
    else:
        forecast.points[0].timestamp += timedelta(days=day_offset)
    state = WorkflowState(site_config=site, panel_id="test-1", final_forecast=forecast)
    hook = InverterControlHook(enabled=True, tou_start_hour=None, tou_end_hour=None)
    with (
        patch("solar_forecast.workflow.datetime", _fixed_now(now)),
        patch("solar_forecast.workflow.InverterControlHook", return_value=hook),
        patch("solar_forecast.workflow._trigger_pre_charge", new_callable=AsyncMock) as trigger,
        patch("solar_forecast.workflow._post_daily_forecast", new_callable=AsyncMock) as publish,
    ):
        result = await inverter_control_hook_node(state)
    trigger.assert_not_awaited()
    publish.assert_awaited_once_with(hook, forecast, "America/Los_Angeles")
    assert "Pre-charge suppressed: today's forecast is unavailable" in result.warnings
    assert "inverter_control_hook" in result.completed_steps


@pytest.mark.asyncio
async def test_precharge_preserves_a_real_zero_forecast():
    """A present zero is distinct from an absent local calendar day."""
    site = create_test_site()
    now = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    forecast = _forecast_for_day(0, now)
    state = WorkflowState(site_config=site, panel_id="test-1", final_forecast=forecast)
    hook = InverterControlHook(enabled=True, tou_start_hour=None, tou_end_hour=None)
    with (
        patch("solar_forecast.workflow.datetime", _fixed_now(now)),
        patch("solar_forecast.workflow.InverterControlHook", return_value=hook),
        patch("solar_forecast.workflow._trigger_pre_charge", new_callable=AsyncMock) as trigger,
        patch("solar_forecast.workflow._post_daily_forecast", new_callable=AsyncMock),
    ):
        await inverter_control_hook_node(state)
    trigger.assert_awaited_once_with(hook, 0.0, now.strftime("%Y-%m-%d"))


def test_daily_kwh_by_date_utc():
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast
    from solar_forecast.workflow import _daily_kwh_by_date

    base = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)
    forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=6,
        points=[
            ForecastPoint(
                timestamp=base + timedelta(hours=h),
                energy_wh=1000,
                power_w=0,
                confidence_lower=0,
                confidence_upper=0,
                method=ForecastMethod.ENSEMBLE,
            )
            for h in range(6)
        ],
        method=ForecastMethod.ENSEMBLE,
    )

    daily = _daily_kwh_by_date(forecast.points, "UTC")
    assert daily == {"2026-08-22": 6.0}


def test_daily_kwh_by_date_timezone_split():
    """Points near midnight split across local dates when TZ shifts the day."""
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast
    from solar_forecast.workflow import _daily_kwh_by_date

    # 2026-08-22 23:00 UTC == 2026-08-23 01:00 in Europe/Amsterdam (UTC+2 in summer)
    forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=4,
        points=[
            ForecastPoint(
                timestamp=datetime(2026, 8, 22, 21, 0, tzinfo=UTC) + timedelta(hours=h),
                energy_wh=500,
                power_w=0,
                confidence_lower=0,
                confidence_upper=0,
                method=ForecastMethod.ENSEMBLE,
            )
            for h in range(4)
        ],
        method=ForecastMethod.ENSEMBLE,
    )

    daily = _daily_kwh_by_date(forecast.points, "Europe/Amsterdam")
    assert daily == {"2026-08-22": 0.5, "2026-08-23": 1.5}


@pytest.mark.asyncio
async def test_post_daily_forecast_payload():
    """Daily summary publishes today/tomorrow kWh to MQTT topic."""
    from solar_forecast.model import ForecastMethod, ForecastPoint, GenerationForecast
    from solar_forecast.workflow import _post_daily_forecast

    now = datetime.now(UTC)
    points = [
        ForecastPoint(
            timestamp=now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=h),
            energy_wh=2000,
            power_w=0,
            confidence_lower=0,
            confidence_upper=0,
            method=ForecastMethod.ENSEMBLE,
        )
        for h in range(48)
    ]
    forecast = GenerationForecast(
        site_id="test-site",
        panel_id="test-1",
        forecast_horizon_hours=48,
        points=points,
        method=ForecastMethod.ENSEMBLE,
    )
    hook = InverterControlHook(enabled=True, site_id="my-site")

    with patch("solar_forecast.workflow.deliver") as mock_single:
        await _post_daily_forecast(hook, forecast, "Europe/Amsterdam")

    assert mock_single.call_count == 1
    call_kwargs = mock_single.call_args[1]
    assert mock_single.call_args.args[0] == "localhost"
    assert mock_single.call_args.args[1] == 1883
    assert call_kwargs["retain"] is True
    topic = mock_single.call_args.args[2]
    assert topic == "solar_forecast/my-site/forecast_json"

    payload = mock_single.call_args.args[3]
    assert payload["site_id"] == "test-site"
    assert "today_kwh" in payload or "tomorrow_kwh" in payload


@pytest.mark.asyncio
async def test_fetch_weather_unknown_panel_records_error_without_request():
    state = WorkflowState(site_config=create_test_site(), panel_id="missing-panel")
    with patch("solar_forecast.workflow.OpenMeteoClient") as client:
        client.return_value.fetch_forecast = AsyncMock()
        result = await fetch_weather_node(state)
    assert result.errors == ["Weather fetch failed: Unknown panel ID: missing-panel"]
    client.return_value.fetch_forecast.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, ssl.SSLError, asyncio.CancelledError])
async def test_optional_enhancement_failure_boundary(failure):
    """The workflow preserves base data on provider/TLS failure, never cancellation."""
    base = _forecast_for_day(1000, datetime(2026, 10, 13, tzinfo=UTC))
    state = WorkflowState(
        site_config=create_test_site(),
        panel_id="test-1",
        base_forecast=base,
        weather_forecast=create_mock_weather_forecast(),
    )
    with patch(
        "solar_forecast.model.enhance_with_llm", new=AsyncMock(side_effect=failure("synthetic"))
    ):
        if failure is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await enhance_forecast_node(state)
            assert state.enhanced_forecast is None
            assert not state.warnings
            assert "enhance_forecast" not in state.completed_steps
        else:
            result = await enhance_forecast_node(state)
            assert result.enhanced_forecast is base
            assert result.enhanced_forecast.points
            assert result.enhanced_forecast.total_energy_wh() == 1000
            assert len(result.warnings) == 1
            assert "LLM enhancement failed" in result.warnings[0]
            assert "enhance_forecast" in result.completed_steps
