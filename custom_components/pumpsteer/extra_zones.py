"""Passive zone observations. HA report time is not physical measurement time.

Ported from PumpSteer 81632a494063aa5b8e9fc05a6bf2cff69fcab99d (AGPL-3.0).
"""

import logging
from datetime import datetime, timedelta, timezone

from homeassistant.core import callback

from .control_ramps import elapsed_seconds
from .utils import (
    TEMPERATURE_TIME,
    parse_temperature_time,
    safe_float,
    temperature_from_state,
    temperature_report_time,
)

_LOGGER = logging.getLogger(__name__)

_EVENTS = ("temperature", "forecast", "heat_shortage", "sensor_fault")
_GAP = timedelta(minutes=35)
_MAX_AGE = timedelta(minutes=60)
_CLIMATE_GAP = timedelta(minutes=5)


def zone_minimum_temperature(config, prefix=""):
    """Read the room minimum or the active limit from an older installation."""
    minimum = config.get(prefix + "minimum_temperature")
    if minimum is not None:
        return safe_float(minimum)
    legacy_key = (
        "comfort_threshold"
        if config.get(prefix + "profile") == "comfort"
        else "threshold"
    )
    return safe_float(config.get(prefix + legacy_key))


def zone_restore_data(diagnostics):
    """Keep only four zone signatures and their alarm delivery state across reloads."""
    saved = {}
    if not isinstance(diagnostics, dict):
        return saved
    for slot in ("1", "2", "3", "4"):
        zone = diagnostics.get(slot)
        if not isinstance(zone, dict):
            continue
        entity = zone.get("entity")
        if not isinstance(entity, str) or not 0 < len(entity) <= 255:
            continue
        record = {"entity": entity}
        for key in ("profile", "climate", "last_event", "last_event_at", "accepted_at"):
            value = zone.get(key)
            if isinstance(value, str) and len(value) <= 255:
                record[key] = value
        for key in ("threshold", "alarm_delay_minutes", "accepted_temperature"):
            value = zone.get(key)
            if type(value) in (int, float) and -1000 <= value <= 1000:
                record[key] = value
        for key in (
            "enabled",
            "alarm_active",
            "notification_sent",
            "episode_active",
            "episode_notified",
            "recovery_pending",
        ):
            if key in zone:
                record[key] = zone[key] is True
        for key in ("events", "notifications_sent"):
            flags = zone.get(key)
            if isinstance(flags, dict):
                record[key] = {
                    event: flags[event] is True
                    for event in (*_EVENTS, "recovery")
                    if event in flags
                }
        saved[slot] = record
    return saved


def _fresh(state, now, max_age=_MAX_AGE):
    attrs = getattr(state, "attributes", {}) or {}
    try:
        return (
            state is not None
            and getattr(state, "state", None) not in (None, "unknown", "unavailable")
            and not attrs.get("restored")
            and timedelta(0) <= now - state.last_reported
            and (max_age is None or now - state.last_reported <= max_age)
        )
    except (TypeError, AttributeError, OverflowError):
        return False


def _temperature(state, now, max_age=_MAX_AGE):
    if (
        _fresh(state, now, max_age)
        and (stamp := temperature_report_time(state)) is not None
        and (
            max_age is None
            or now.timestamp() - stamp.timestamp() <= max_age.total_seconds()
        )
        and (getattr(state, "attributes", {}) or {}).get("unit_of_measurement") == "°C"
    ):
        return temperature_from_state(state)
    return None


def _trend(samples):
    """Least squares over continuous reports; expose fit before extrapolating."""
    if len(samples) < 7 or samples[-1][0] - samples[0][0] < timedelta(minutes=30):
        return None, None
    xs = [(s[0] - samples[0][0]).total_seconds() / 3600 for s in samples]
    ys = [s[1] for s in samples]
    xmean, ymean = sum(xs) / len(xs), sum(ys) / len(ys)
    xx = sum((x - xmean) ** 2 for x in xs)
    yy = sum((y - ymean) ** 2 for y in ys)
    xy = sum((x - xmean) * (y - ymean) for x, y in zip(xs, ys))
    slope = xy / xx
    fit = min(1.0, max(0.0, xy * xy / (xx * yy))) if yy > 1e-12 else 1.0
    return slope, fit


def zone_notification_message(alert, language="sv"):
    """Explain a passive zone alert using only qualified observation fields."""
    swedish = str(language).lower().split("-")[0] in ("sv", "se")

    def number(value):
        text = f"{value:.1f}"
        return text.replace(".", ",") if swedish else text

    event = alert["event"]
    value, threshold = alert.get("temperature"), alert.get("threshold")
    labels = {
        "temperature": ("Temperaturlarm", "Low temperature"),
        "forecast": ("Temperaturen sjunker", "Temperature falling"),
        "heat_shortage": ("Svag värmerespons", "Weak heating response"),
        "sensor_fault": (
            "Temperaturgivaren är otillgänglig",
            "Temperature sensor unavailable",
        ),
        "recovery": ("Återhämtning", "Alert cleared"),
    }
    label = labels[event][0 if swedish else 1]
    message = f"{alert['name']}: {label}."
    if value is not None:
        message += f" {number(value)} °C."
    if event in ("temperature", "forecast") and threshold is not None:
        limit = "Gräns" if swedish else "Limit"
        message += f" {limit} {number(threshold)} °C."
    if event == "forecast" and alert.get("estimated_hours") is not None:
        hours = number(alert["estimated_hours"])
        message += (
            f" Möjligen inom {hours} h." if swedish else f" Possibly within {hours} h."
        )
    return message


class ExtraZones:
    def __init__(self, restored=None, started_at=None):
        self._started_at = started_at
        self._zones = {}
        self._restored = restored if isinstance(restored, dict) else {}

    def alarm_deadline(self):
        """Return the next pending temperature alarm across configured zones."""
        return min(
            (zone["alarm_due"] for zone in self._zones.values() if zone["alarm_due"]),
            default=None,
        )

    def mark_sent(self, slot, event="temperature"):
        self._zones[slot]["sent"][event] = True
        if event == "recovery":
            self._zones[slot]["recovery_pending"] = False
            self._zones[slot]["episode_notified"] = False
            self._zones[slot]["resolved"] = False
        else:
            self._zones[slot]["episode_notified"] = True

    def mark_delivered(self, alert):
        """Acknowledge delivery even when the same episode resolved in flight."""
        zone = self._zones.get(alert["slot"])
        if (
            zone is None
            or zone["generation"] is not alert["generation"]
            or zone["episode_serial"] != alert.get("episode_serial")
        ):
            return None
        event = alert["event"]
        if event == "recovery":
            if not zone["recovery_pending"]:
                return None
            self.mark_sent(alert["slot"], event)
        else:
            zone["episode_notified"] = True
            if zone["events"].get(event):
                zone["sent"][event] = True
            if not zone["episode"] and zone["resolved"]:
                zone["recovery_pending"] = True
            elif not zone["episode"]:
                # The observation became uncertain or fell again while a
                # successful delivery was in flight. Keep the notified episode
                # open until a new report actually confirms recovery.
                zone["episode"] = True
        return {
            "notifications_sent": dict(zone["sent"]),
            "episode_active": zone["episode"],
            "episode_notified": zone["episode_notified"],
            "recovery_pending": zone["recovery_pending"],
        }

    def notification_current(self, alert):
        zone = self._zones.get(alert["slot"])
        if (
            zone is None
            or zone["generation"] is not alert["generation"]
            or zone["episode_serial"] != alert.get("episode_serial")
        ):
            return False
        event = alert["event"]
        return (
            zone["recovery_pending"]
            if event == "recovery"
            else zone["events"].get(event, False)
        )

    def _validated_temperature(self, zone, state, now, threshold):
        """Return (value, report, valid) enforcing timestamp order without mutating state."""
        value = _temperature(state, now, None)
        valid = value is not None and threshold is not None
        report = temperature_report_time(state)
        if isinstance(report, datetime) and report.utcoffset() is not None:
            report = report.astimezone(timezone.utc)
        attrs = getattr(state, "attributes", None) or {}
        # A gap can reset a trend, but must never erase the ordering of reports.
        if valid and zone["report"] is not None:
            if report < zone["report"] or (
                report == zone["report"]
                and TEMPERATURE_TIME in attrs
                and value != zone["accepted_temperature"]
            ):
                valid = False
        if valid and zone["restored_active"] and self._started_at is not None:
            if report <= self._started_at:
                valid = False
        return value, report, valid

    def notification_payload(self, alert, now, states):
        """Recheck the observations before an asynchronously queued message."""
        if not self.notification_current(alert):
            return None
        now = now.astimezone(timezone.utc)
        zone = self._zones[alert["slot"]]
        entity, threshold, _, climate_entity, _ = zone["signature"]
        state = states.get(entity)
        value, report, valid = self._validated_temperature(zone, state, now, threshold)
        event = alert["event"]
        if event == "sensor_fault":
            if valid:
                return None
        else:
            if (
                not valid
                or value != alert.get("temperature")
                or report != zone["report"]
            ):
                return None
            if event == "recovery" and (threshold is None or value < threshold + 0.5):
                return None
            if event in ("forecast", "heat_shortage") and now - zone["report"] > _GAP:
                return None
        payload = {**alert, "entity": entity}
        climate = states.get(climate_entity) if climate_entity else None
        if (
            not _fresh(climate, now, _CLIMATE_GAP)
            or getattr(climate, "last_reported", None) != zone["climate_report"]
        ):
            if event == "heat_shortage":
                return None
            payload.update(
                heat_demand=None,
                heat_demand_source=None,
                climate_setpoint=None,
                heat_response_qualified=False,
            )
            payload.pop("related_events", None)
        return payload

    def observe(
        self,
        now,
        configs,
        states,
        outdoor=None,
        outdoor_max_age_minutes=5,
        climate_temperature_unit=None,
    ):
        now = now.astimezone(timezone.utc)
        result, alerts = {}, []
        active = set()
        outdoor_value = _temperature(
            outdoor, now, timedelta(minutes=outdoor_max_age_minutes)
        )
        for slot, cfg in enumerate(configs, 1):
            entity = cfg.get("entity")
            if not entity:
                continue
            active.add(slot)
            threshold = zone_minimum_temperature(cfg)
            delay = safe_float(cfg.get("alarm_delay_minutes"))
            delay = min(240, max(1, delay if delay is not None else 15))
            signature = (
                entity,
                threshold,
                bool(cfg.get("enabled")),
                cfg.get("climate"),
                delay,
            )
            zone = self._zones.get(slot)
            if zone is None or zone["signature"] != signature:
                saved = self._restored.pop(str(slot), {})
                same = isinstance(saved, dict) and (
                    saved.get("entity") == entity
                    and saved.get("threshold") == threshold
                    and bool(saved.get("enabled")) == bool(cfg.get("enabled"))
                    and saved.get("climate") == cfg.get("climate")
                    and saved.get("alarm_delay_minutes", 15) == delay
                )
                events = {e: False for e in _EVENTS}
                sent = {}
                if same:
                    saved_events = saved.get("events", {})
                    if isinstance(saved_events, dict):
                        events.update({e: saved_events.get(e) is True for e in _EVENTS})
                    events["temperature"] |= saved.get("alarm_active") is True
                    saved_sent = saved.get("notifications_sent", {})
                    if isinstance(saved_sent, dict):
                        sent = {
                            e: saved_sent.get(e) is True for e in (*_EVENTS, "recovery")
                        }
                    sent["temperature"] = (
                        sent.get("temperature", False)
                        or saved.get("notification_sent") is True
                    )
                episode_notified = bool(
                    same
                    and (
                        saved.get("episode_notified") is True
                        if "episode_notified" in saved
                        else any(sent.get(event) is True for event in _EVENTS)
                    )
                )
                zone = {
                    "signature": signature,
                    "generation": object(),
                    "alarm_due": None,
                    "started": now,
                    "restored_active": bool(
                        same
                        and (
                            any(events.values())
                            or saved.get("episode_active")
                            or saved.get("recovery_pending")
                        )
                    ),
                    "seen": False,
                    "last": None,
                    "report": parse_temperature_time(saved.get("accepted_at"))
                    if same
                    else None,
                    "accepted_temperature": saved.get("accepted_temperature")
                    if same
                    else None,
                    "samples": [],
                    "heat_since": None,
                    "climate_report": None,
                    "events": events,
                    "sent": sent,
                    "episode": same
                    and (saved.get("episode_active") is True or any(events.values())),
                    "episode_serial": int(
                        same
                        and (
                            saved.get("episode_active") is True
                            or any(events.values())
                            or saved.get("recovery_pending") is True
                        )
                    ),
                    "episode_notified": episode_notified,
                    "resolved": same and saved.get("recovery_pending") is True,
                    "recovery_pending": same
                    and saved.get("recovery_pending") is True
                    and episode_notified,
                    "last_event": saved.get("last_event") if same else None,
                    "last_event_at": saved.get("last_event_at") if same else None,
                }
                self._zones[slot] = zone
            state = states.get(entity)
            value, report, valid = self._validated_temperature(
                zone, state, now, threshold
            )
            if valid and zone["restored_active"] and self._started_at is not None:
                zone["restored_active"] = False
            climate = states.get(cfg.get("climate")) if cfg.get("climate") else None
            climate_fresh = _fresh(climate, now, _CLIMATE_GAP)
            climate_attrs = getattr(climate, "attributes", {}) or {}
            climate_unit = (
                climate_attrs.get("temperature_unit") or climate_temperature_unit
            )
            raw_setpoint = climate_attrs.get("temperature")
            setpoint = (
                safe_float(raw_setpoint, -100, 200)
                if climate_fresh and not isinstance(raw_setpoint, bool)
                else None
            )
            demand, valve, demand_source, valve_source = None, None, None, None
            if climate_fresh:
                action = climate_attrs.get("hvac_action")
                explicit = []
                for key in ("pi_heating_demand", "valve_position", "heating_demand"):
                    raw = climate_attrs.get(key)
                    reading = None if isinstance(raw, bool) else safe_float(raw)
                    if reading is not None and 0 <= reading <= 100:
                        if valve is None:
                            valve, valve_source = reading, key
                        if key != "valve_position":
                            explicit.append((key, reading > 0))
                if action == "heating":
                    demand = True
                    demand_source = "hvac_action"
                elif action in ("idle", "off", "cooling", "drying", "fan"):
                    demand = False
                    demand_source = "hvac_action"
                elif valve is not None:
                    demand = valve > 0
                    demand_source = valve_source
                if explicit:
                    explicit_demand = explicit[0][1]
                    if any(value != explicit_demand for _, value in explicit) or (
                        demand_source == "hvac_action" and demand != explicit_demand
                    ):
                        demand, demand_source = None, None
                    else:
                        demand, demand_source = explicit_demand, explicit[0][0]
            climate_report = getattr(climate, "last_reported", None)
            if (
                isinstance(climate_report, datetime)
                and climate_report.utcoffset() is not None
            ):
                climate_report = climate_report.astimezone(timezone.utc)
            if demand is True and zone["climate_report"] is not None:
                if (
                    not timedelta(0)
                    <= climate_report - zone["climate_report"]
                    <= _CLIMATE_GAP
                ):
                    zone["heat_since"] = None
            zone["climate_report"] = climate_report if climate_fresh else None
            previous = zone["events"].copy()
            enabled = bool(cfg.get("enabled"))
            continuous = (
                (
                    zone["last"] is not None
                    and timedelta(0) <= now - zone["last"] <= _GAP
                    and zone["report"] is not None
                    and isinstance(report, datetime)
                    and now - report <= _GAP
                    and timedelta(0) <= report - zone["report"] <= _GAP
                )
                if valid
                else False
            )
            # An invalid or out-of-order state breaks a pending alarm.
            if not valid or (zone["last"] is not None and now < zone["last"]):
                zone["alarm_due"] = None
            if not continuous:
                zone["heat_since"] = None
                zone["samples"].clear()
            new_report = valid and report != zone["report"]
            if valid:
                zone["seen"] = True
                if new_report and (
                    not zone["samples"]
                    or report - zone["samples"][-1][0] >= timedelta(minutes=1)
                ):
                    zone["samples"].append(
                        (
                            report,
                            value,
                            outdoor_value,
                            temperature_report_time(outdoor),
                        )
                    )
                zone["samples"] = [
                    s for s in zone["samples"] if now - s[0] <= timedelta(hours=2)
                ][-128:]
            if valid and enabled:
                if value < threshold:
                    if not zone["events"]["temperature"]:
                        if zone["alarm_due"] is None:
                            zone["alarm_due"] = now + timedelta(minutes=delay)
                        if now >= zone["alarm_due"]:
                            zone["events"]["temperature"] = True
                            zone["alarm_due"] = None
                else:
                    zone["alarm_due"] = None
                    if value >= threshold + 0.5:
                        zone["events"]["temperature"] = False
                if demand is True:
                    if zone["heat_since"] is None:
                        zone["heat_since"] = now
                else:
                    zone["heat_since"] = None
            zone["last"] = now if valid else None
            if valid:
                zone["report"] = report
                zone["accepted_temperature"] = value
            samples = zone["samples"]
            trend, fit = _trend(samples)
            relative_samples = [
                (s[0], s[1] - s[2]) for s in samples if s[2] is not None
            ]
            # Reusing one outdoor reading does not establish outdoor coverage.
            outdoor_reports = {s[3] for s in samples if s[3] is not None}
            outdoor_covered = (
                len(relative_samples) == len(samples)
                and len(outdoor_reports) >= 7
                and all(
                    s[3] is not None and -_GAP <= s[0] - s[3] <= _GAP for s in samples
                )
            )
            relative, _ = _trend(relative_samples) if outdoor_covered else (None, None)
            eta = None
            if (
                valid
                and trend is not None
                and fit >= 0.8
                and trend < -0.1
                and value > threshold
            ):
                eta = (value - threshold) / -trend
            consistent = True
            if trend is not None:
                mean_hours = sum(
                    (s[0] - samples[0][0]).total_seconds() / 3600 for s in samples
                ) / len(samples)
                last_hours = (samples[-1][0] - samples[0][0]).total_seconds() / 3600
                predicted_last = sum(s[1] for s in samples) / len(samples) + trend * (
                    last_hours - mean_hours
                )
                consistent = abs(value - predicted_last) <= 0.3
                if not consistent:
                    eta = None
            events = zone["events"]
            if enabled:
                events["sensor_fault"] = not valid and (
                    previous["sensor_fault"]
                    or zone["seen"]
                    or now - zone["started"] >= _MAX_AGE
                )
                if valid:
                    if eta is not None and eta <= 2:
                        events["forecast"] = True
                    elif trend is not None and (
                        trend >= -0.1 or (eta is not None and eta > 3)
                    ):
                        events["forecast"] = False
                    elif (
                        zone["episode"] and value >= threshold + 0.5 and not continuous
                    ):
                        # A fresh healthy report after a gap can resolve an old episode.
                        events["forecast"] = False
                    if value <= threshold or (
                        not consistent
                        and value > predicted_last + 0.3
                        and value >= threshold + 0.5
                    ):
                        events["forecast"] = False
                heat_samples = [
                    s
                    for s in samples
                    if zone["heat_since"] is not None and s[0] >= zone["heat_since"]
                ]
                heat_trend, heat_fit = _trend(heat_samples)
                if demand is False:
                    events["heat_shortage"] = False
                elif valid and value >= threshold + 0.5:
                    events["heat_shortage"] = False
                elif heat_trend is not None and heat_fit >= 0.8:
                    events["heat_shortage"] = heat_trend <= 0.1 and value < threshold
                # Unknown telemetry neither proves failure nor proves recovery.
            else:
                events.update({e: False for e in _EVENTS})
                zone["episode"] = False
                zone["recovery_pending"] = False
                zone["episode_notified"] = False
                zone["resolved"] = False
                zone["sent"].clear()
            if not valid or value < threshold + 0.5:
                zone["resolved"] = False
            if zone["recovery_pending"] and (not valid or value < threshold + 0.5):
                zone["recovery_pending"] = False
                zone["episode"] = enabled
            current = any(events.values())
            if enabled and current:
                if not zone["episode"] and not zone["recovery_pending"]:
                    zone["episode_serial"] += 1
                    zone["episode_notified"] = False
                zone["resolved"] = False
                zone["episode"] = True
                zone["recovery_pending"] = False
                zone["sent"]["recovery"] = False
            recovered = (
                enabled
                and valid
                and new_report
                and value >= threshold + 0.5
                and not current
                and zone["episode"]
            )
            if recovered:
                zone["episode"] = False
                zone["resolved"] = True
                zone["recovery_pending"] = zone["episode_notified"]
                zone["last_event"] = "recovery"
                zone["last_event_at"] = now.isoformat()
            for event in _EVENTS:
                if not events[event] and (
                    event == "temperature" or not zone["episode"]
                ):
                    zone["sent"][event] = False
            slot_alert_start = len(alerts)
            for event in (*_EVENTS, "recovery"):
                raised = (
                    events.get(event, False)
                    if event != "recovery"
                    else zone["recovery_pending"]
                )
                if event in ("temperature", "forecast", "heat_shortage") and not valid:
                    raised = False
                if event == "temperature" and valid and value >= threshold:
                    raised = False
                if event == "forecast" and eta is None:
                    raised = False
                if event == "heat_shortage" and (
                    demand is not True
                    or heat_trend is None
                    or heat_fit is None
                    or heat_fit < 0.8
                ):
                    raised = False
                if raised and event != "recovery" and not previous[event]:
                    zone["last_event"] = event
                    zone["last_event_at"] = now.isoformat()
                if raised and not zone["sent"].get(event):
                    alerts.append(
                        {
                            "generation": zone["generation"],
                            "episode_serial": zone["episode_serial"],
                            "slot": slot,
                            "name": cfg.get("name") or entity,
                            "event": event,
                            "temperature": value if valid else None,
                            "threshold": threshold,
                            "estimated_hours": eta,
                            "trend_c_per_hour": trend
                            if valid and fit is not None and fit >= 0.8 and consistent
                            else None,
                            "climate_setpoint": setpoint,
                            "climate_temperature_unit": climate_unit,
                            "climate_configured": bool(cfg.get("climate")),
                            "heat_demand": demand,
                            "heat_demand_source": demand_source,
                            "heat_response_qualified": bool(
                                events["heat_shortage"]
                                and demand is True
                                and heat_trend is not None
                                and heat_fit is not None
                                and heat_fit >= 0.8
                            ),
                        }
                    )
            slot_alerts = alerts[slot_alert_start:]
            temperature_alert = next(
                (a for a in slot_alerts if a["event"] == "temperature"), None
            )
            heat_alert = next(
                (a for a in slot_alerts if a["event"] == "heat_shortage"), None
            )
            if temperature_alert is not None and heat_alert is not None:
                temperature_alert["related_events"] = ["heat_shortage"]
                alerts.remove(heat_alert)
            status = (
                "disabled"
                if not enabled
                else "unavailable"
                if not valid
                else "alarm"
                if events["temperature"]
                else "heat_shortage"
                if events["heat_shortage"]
                else "forecast"
                if events["forecast"]
                else "pending"
                if zone["alarm_due"]
                else "normal"
            )
            result[str(slot)] = {
                "name": cfg.get("name") or entity,
                "entity": entity,
                "temperature": value if valid else None,
                "status": status,
                "last_reported": report.isoformat()
                if isinstance(report, datetime)
                else None,
                "accepted_at": zone["report"].isoformat() if zone["report"] else None,
                "accepted_temperature": zone["accepted_temperature"],
                "report_fresh": valid,
                "physical_measurement_time": "unknown",
                "trend_c_per_hour": trend,
                "trend_fit": fit,
                "relative_trend_c_per_hour": relative,
                "estimated_hours_to_threshold": eta,
                "trend_quality": "observational"
                if trend is not None and fit >= 0.8
                else "noisy"
                if trend is not None
                else "insufficient_data",
                "forecast_uncertainty": "linear_extrapolation_not_verified"
                if eta is not None
                else "insufficient_evidence",
                "threshold": threshold,
                "enabled": cfg.get("enabled"),
                "alarm_delay_minutes": delay,
                "events": dict(events),
                "alarm_active": events["temperature"],
                "notification_sent": zone["sent"].get("temperature", False),
                "notifications_sent": dict(zone["sent"]),
                "episode_active": zone["episode"],
                "episode_notified": zone["episode_notified"],
                "recovery_pending": zone["recovery_pending"],
                "last_event": zone["last_event"],
                "last_event_at": zone["last_event_at"],
                "climate": cfg.get("climate"),
                "climate_status": "current"
                if climate_fresh
                else "unavailable"
                if cfg.get("climate")
                else "not_configured",
                "climate_setpoint": safe_float(climate_attrs.get("temperature"))
                if climate_fresh
                else None,
                "climate_temperature_unit": climate_attrs.get("temperature_unit")
                if climate_fresh
                else None,
                "climate_action": climate_attrs.get("hvac_action")
                if climate_fresh
                else None,
                "valve_demand_percent": valve,
                "heat_demand": demand,
                "heat_response_c_per_hour": heat_trend
                if enabled and demand is True
                else None,
                "heat_response": "insufficient_data"
                if demand is None
                else "suspected_insufficient"
                if events["heat_shortage"]
                else "observational",
            }
            # Preserve the signature read by older versions on rollback.
            if cfg.get("profile"):
                result[str(slot)]["profile"] = cfg["profile"]
        for slot in set(self._zones) - active:
            del self._zones[slot]
        return result, alerts


class ExtraZoneController:
    """HA lifecycle, scheduling, and notification orchestration for passive extra zones."""

    def __init__(self, sensor, *, track_state_change=None, call_later=None):
        self._sensor = sensor
        self.hass = sensor.hass
        self._track_state_change = track_state_change
        self._call_later = call_later
        self.diagnostics = {}
        self.restore = {}
        self.started_at = None
        self._entities = frozenset()
        self._unsubscribe = None
        self._alarm_cancel = None
        self._extra_zones = None
        self._notify_tasks = {}

    def _write_state(self) -> None:
        if getattr(self._sensor, "platform", None) is not None:
            self._sensor.async_write_ha_state()

    def restore_from(self, raw_restore) -> None:
        self.restore = zone_restore_data(raw_restore)

    def export_restore(self) -> dict:
        return zone_restore_data(self.diagnostics or self.restore)

    def _watch_entities(self, entities) -> None:
        if entities == self._entities:
            return
        if self._unsubscribe is not None:
            self._unsubscribe()
        self._entities = entities
        if entities:
            if self._track_state_change is None:
                from homeassistant.helpers.event import async_track_state_change_event

                track = async_track_state_change_event
            else:
                track = self._track_state_change
            self._unsubscribe = track(self.hass, entities, self._refresh)
        else:
            self._unsubscribe = None

    def _schedule_alarm(self, deadline, now) -> None:
        if self._alarm_cancel is not None:
            self._alarm_cancel()
        if deadline is not None:
            if self._call_later is None:
                from homeassistant.helpers.event import async_call_later

                schedule = async_call_later
            else:
                schedule = self._call_later
            self._alarm_cancel = schedule(
                self.hass, elapsed_seconds(deadline, now), self._refresh
            )
        else:
            self._alarm_cancel = None

    @callback
    def _refresh(self, _event_or_time) -> None:
        """Observe zone changes and alarm deadlines without running control."""
        self.observe()
        if not self._sensor._update_in_progress:
            self._write_state()

    def observe(self) -> None:
        """Update passive zone evidence after ordinary control has finished."""
        if self._sensor._temperature_unloaded:
            return
        import homeassistant.util.dt as dt_util

        now = dt_util.now()
        cfg = self._sensor._entry_options()
        entities = frozenset(
            entity for i in range(1, 5) if (entity := cfg.get(f"zone_{i}_entity"))
        )
        self._watch_entities(entities)
        deadline = None
        if entities:
            try:
                if self._extra_zones is None:
                    self._extra_zones = ExtraZones(
                        self.restore,
                        started_at=self.started_at,
                    )
                    self.restore = {}
                    self._sensor._attributes.pop("extra_temperature_zones", None)
                zones = [
                    {
                        field: cfg.get(f"zone_{i}_{field}")
                        for field in (
                            "name",
                            "entity",
                            "threshold",
                            "enabled",
                            "climate",
                            "profile",
                            "comfort_threshold",
                            "minimum_temperature",
                            "notify_service",
                            "alarm_delay_minutes",
                        )
                    }
                    for i in range(1, 5)
                ]
                outdoor_id = getattr(
                    getattr(self._sensor, "_temperature_cycle", None),
                    "outdoor_entity",
                    None,
                )
                cutoff = (
                    self._sensor._temperature_cutoff(cfg, outdoor=True)
                    if outdoor_id
                    else None
                )
                self.diagnostics, alerts = self._extra_zones.observe(
                    now,
                    zones,
                    self.hass.states,
                    outdoor=self.hass.states.get(outdoor_id) if outdoor_id else None,
                    outdoor_max_age_minutes=max(0, elapsed_seconds(now, cutoff) / 60)
                    if cutoff is not None
                    else 5,
                    climate_temperature_unit=getattr(
                        getattr(getattr(self.hass, "config", None), "units", None),
                        "temperature_unit",
                        None,
                    ),
                )
                deadline = self._extra_zones.alarm_deadline()
                for alert in alerts:
                    event = alert["event"]
                    if event in ("forecast", "heat_shortage") and not cfg.get(
                        "zone_trend_notifications"
                    ):
                        continue
                    if event == "sensor_fault" and not cfg.get(
                        "zone_fault_notifications"
                    ):
                        continue
                    slot = alert["slot"]
                    service = zones[slot - 1].get("notify_service") or cfg.get(
                        "zone_notify_service", ""
                    )
                    if isinstance(service, str) and service.startswith(
                        ("notify.", "entity:notify.")
                    ):
                        self._queue_notification(self._extra_zones, alert, service)
            except Exception:
                self.diagnostics = {}
                _LOGGER.exception("Passive extra zone monitoring failed")
        else:
            for _, task in list(self._notify_tasks.values()):
                task.cancel()
            self.diagnostics = {}
            self.restore = {}
            self._sensor._attributes.pop("extra_temperature_zones", None)
            self._extra_zones = None
        self._schedule_alarm(deadline, now)

    def _queue_notification(self, monitor, alert, service) -> None:
        """Deliver outside the control task; acknowledge only a current event."""
        import asyncio

        key = (alert["slot"], alert["event"])
        pending = self._notify_tasks.get(key)
        if pending is not None:
            if pending[0]["generation"] is alert["generation"]:
                return
            pending[1].cancel()
        create_task = getattr(self.hass, "async_create_task", asyncio.create_task)
        task = create_task(self._send_notification(monitor, alert, service))
        self._notify_tasks[key] = (alert, task)

        def done(finished):
            if self._notify_tasks.get(key, (None, None))[1] is finished:
                self._notify_tasks.pop(key, None)

        task.add_done_callback(done)

    async def _send_notification(self, monitor, alert, service) -> None:
        import asyncio

        import homeassistant.util.dt as dt_util
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        from .notify import notification_action
        from .source_names import source_labels

        try:
            if self._sensor._temperature_unloaded or not monitor.notification_current(
                alert
            ):
                return
            slot = alert["slot"]
            payload = monitor.notification_payload(
                alert, dt_util.now(), self.hass.states
            )
            if payload is None:
                return
            cfg = self._sensor._entry_options()
            source = f"zone_{slot}_entity"
            if cfg.get(source) != payload["entity"]:
                return
            payload["name"] = source_labels(self.hass, cfg)[source]
            language = getattr(getattr(self.hass, "config", None), "language", "sv")
            message = zone_notification_message(payload, language)
            async with asyncio.timeout(30):
                await self.hass.services.async_call(
                    *notification_action(service, {"message": message}),
                    blocking=True,
                )
            if self._extra_zones is not monitor:
                return
            acknowledged = monitor.mark_delivered(alert)
            if acknowledged is None:
                return
            diagnostic = self.diagnostics[str(slot)]
            for related in payload.get("related_events", ()):
                if monitor.notification_current({**alert, "event": related}):
                    monitor.mark_sent(slot, related)
                    acknowledged["notifications_sent"][related] = True
            diagnostic.update(acknowledged)
            diagnostic["notification_sent"] = acknowledged["notifications_sent"].get(
                "temperature", False
            )
            async_dispatcher_send(self.hass, self._sensor._input_temperature_signal)
            self._write_state()
        except Exception:
            _LOGGER.warning(
                "Zone notification failed for slot %s", alert["slot"], exc_info=True
            )

    async def async_unload(self) -> None:
        import asyncio
        import homeassistant.util.dt as dt_util

        self._watch_entities(frozenset())
        self._schedule_alarm(None, dt_util.now())
        pending = list(self._notify_tasks.values())
        for _, task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
