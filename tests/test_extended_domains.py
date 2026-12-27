"""Tests for badge challenges, running physiology, HR zones, gear, strength sets, and race/event ops."""

from __future__ import annotations

from pathlib import Path

import pytest

from garmin_mcp.config import Settings, WriteMode
from garmin_mcp.domains import WriteBlockedError
from garmin_mcp.domains.events.service import JetLagFlightSpec
from garmin_mcp.domains.workouts.schemas import EnduranceStepSpec, PlanSpec, WorkoutSpec
from garmin_mcp.runtime import build_container
from tests.fakes import FakeGarminGateway


def _make_settings(tmp_path: Path, *, write_mode: WriteMode = "enabled") -> Settings:
    return Settings(
        app_url="http://localhost:8081",
        data_dir=tmp_path,
        write_mode=write_mode,
        write_pacing_ms=0,
    )


async def test_badge_challenges_read_filter_and_guarded_join_leave(tmp_path: Path) -> None:
    fake = FakeGarminGateway(
        today_iso="2027-01-01",
        available_challenges=[
            {
                "uuid": "run-jan-50k",
                "badgeName": "January Run 50K",
                "startDate": "2027-01-01",
                "endDate": "2027-01-31",
                "sportTypeKey": "running",
                "badgeTargetValue": 50000,
                "badgeChallengeUnit": "meters",
                "badgePoints": 2,
                "userJoined": False,
                "requiresConnectPlus": False,
            },
            {
                "uuid": "plus-exclusive",
                "badgeName": "Connect+ Secret Challenge",
                "startDate": "2027-01-01",
                "endDate": "2027-01-31",
                "sportTypeKey": "running",
                "badgeTargetValue": 100000,
                "badgeChallengeUnit": "meters",
                "badgePoints": 4,
                "userJoined": False,
                "isConnectPlus": True,
            },
        ],
        joined_challenges=[
            {
                "uuid": "steps-jan",
                "badgeName": "January 300K Steps",
                "startDate": "2027-01-01",
                "endDate": "2027-01-31",
                "category": "walking",
                "badgeTargetValue": 300000,
                "badgeProgressValue": 75000,
                "badgeChallengeUnit": "steps",
                "badgePoints": 4,
                "userJoined": True,
            }
        ],
    )
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    # Default excludes Connect+ challenges and merges joined + available
    listed = await ctx.badges.list_challenges()
    assert listed["connect_plus_filtered_count"] == 1
    assert listed["count"] == 2
    by_id = {c["uuid"]: c for c in listed["challenges"]}
    assert by_id["steps-jan"]["progress_pct"] == 25.0
    assert by_id["steps-jan"]["remaining_value"] == 225000.0
    assert by_id["run-jan-50k"]["user_joined"] is False

    # Opting in to Connect+ exposes the paid challenge
    with_plus = await ctx.badges.list_challenges(include_connect_plus=True)
    assert with_plus["count"] == 3

    # Two-step join: confirm=False dry-run does not mutate Garmin
    preview = await ctx.badges.join_challenges(["run-jan-50k"], confirm=False, source="mcp")
    assert preview["dry_run"] is True
    assert preview["would_join_count"] == 1
    assert len(fake.joined_challenges) == 1

    # confirm=True joins and logs audit entry
    joined = await ctx.badges.join_challenges(["run-jan-50k"], confirm=True, source="mcp")
    assert joined["dry_run"] is False
    assert joined["joined_count"] == 1
    assert any(c["uuid"] == "run-jan-50k" for c in fake.joined_challenges)

    # Two-step leave
    leave_preview = await ctx.badges.leave_challenge("run-jan-50k", confirm=False, source="mcp")
    assert leave_preview["dry_run"] is True
    assert any(c["uuid"] == "run-jan-50k" for c in fake.joined_challenges)

    left = await ctx.badges.leave_challenge("run-jan-50k", confirm=True, source="mcp")
    assert left["left"] is True
    assert not any(c["uuid"] == "run-jan-50k" for c in fake.joined_challenges)


async def test_staged_only_blocks_all_new_write_tools(tmp_path: Path) -> None:
    fake = FakeGarminGateway(
        hr_zones=[
            {
                "sport": "RUNNING",
                "trainingMethod": "LACTATE_THRESHOLD",
                "maxHeartRateUsed": 194,
                "restingHeartRateUsed": 46,
                "lactateThresholdHeartRateUsed": 176,
                "zone1Floor": 110,
                "zone2Floor": 140,
                "zone3Floor": 153,
                "zone4Floor": 165,
                "zone5Floor": 178,
            }
        ]
    )
    ctx = build_container(settings=_make_settings(tmp_path, write_mode="staged_only"), gateway=fake)

    with pytest.raises(WriteBlockedError):
        await ctx.badges.join_challenges(["x"], confirm=False, source="mcp")
    with pytest.raises(WriteBlockedError):
        await ctx.badges.leave_challenge("x", confirm=False, source="mcp")
    with pytest.raises(WriteBlockedError):
        await ctx.gear.assign_activity_gear(activity_id=1, gear_uuid="g1", confirm=False, source="mcp")
    with pytest.raises(WriteBlockedError):
        await ctx.physiology.update_heart_rate_zones(sport="RUNNING", zone2_floor=142, confirm=False, source="mcp")
    with pytest.raises(WriteBlockedError):
        await ctx.events.create_race_event(name="Buller Gorge", event_date="2027-02-13", confirm=False, source="mcp")
    with pytest.raises(WriteBlockedError):
        await ctx.events.create_calendar_note(note_date="2027-02-12", name="Carb load", confirm=False, source="mcp")


async def test_physiology_snapshot_graceful_partial_and_hr_zone_update(tmp_path: Path) -> None:
    fake = FakeGarminGateway(
        today_iso="2027-01-10",
        lactate_threshold={
            "speed_and_heart_rate": {"calendarDate": "2027-01-09", "speed": 0.355, "heartRate": 176},
            "power": {"functionalThresholdPower": 362, "powerToWeight": 4.21},
        },
        race_predictions={
            "calendarDate": "2027-01-10",
            "time5K": 1350,
            "time10K": 2860,
            "timeHalfMarathon": 6420,
            "timeMarathon": 14100,
        },
        training_status={"trainingStatusFeedbackPhrase": "PRODUCTIVE"},
        load_balance={"monthlyLoadAerobicLow": 420, "monthlyLoadAerobicHigh": 190, "monthlyLoadAnaerobic": 45},
        morning_readiness={"score": 78, "level": "HIGH"},
        hill_score={"overallScore": 54},
        endurance_score={"overallScore": 6420},
        heat_altitude_acclimation={"heatAcclimationPercentage": 35, "altitudeAcclimation": 0},
        fail_sections={"running_economy"},
        hr_zones=[
            {
                "sport": "RUNNING",
                "trainingMethod": "LACTATE_THRESHOLD",
                "maxHeartRateUsed": 194,
                "restingHeartRateUsed": 46,
                "lactateThresholdHeartRateUsed": 176,
                "zone1Floor": 110,
                "zone2Floor": 140,
                "zone3Floor": 153,
                "zone4Floor": 165,
                "zone5Floor": 178,
            }
        ],
    )
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    snap = await ctx.physiology.running_physiology(include_trends=True)
    assert snap["lactate_threshold"]["lactate_threshold_hr"] == 176
    assert snap["lactate_threshold"]["lactate_threshold_pace_min_per_km"] == "4:42"
    assert snap["race_predictions"]["predictions"]["half_marathon"]["formatted"] == "1:47:00"
    assert snap["running_economy"] is None
    assert "running_economy" in snap["unavailable_sections"]
    assert snap["trends"] is not None

    # HR zone validation rejects non-ascending floors
    with pytest.raises(ValueError, match="strictly ascending"):
        await ctx.physiology.update_heart_rate_zones(sport="RUNNING", zone3_floor=139, confirm=False)

    # Preview then confirm HR zone update
    diff = await ctx.physiology.update_heart_rate_zones(sport="RUNNING", zone2_floor=142, confirm=False)
    assert diff["dry_run"] is True
    assert diff["changed_fields"] == ["zone2Floor"]
    assert fake.hr_zones[0]["zone2Floor"] == 140

    done = await ctx.physiology.update_heart_rate_zones(sport="RUNNING", zone2_floor=142, confirm=True)
    assert done["updated"] is True
    assert fake.hr_zones[0]["zone2Floor"] == 142


async def test_gear_tracking_and_strength_exercise_sets(tmp_path: Path) -> None:
    fake = FakeGarminGateway(
        gear_items=[
            {
                "uuid": "shoe-mega",
                "displayName": "ASICS Megablast",
                "gearMakeName": "ASICS",
                "gearModelName": "Megablast",
                "gearTypeName": "Shoes",
                "gearStatusName": "ACTIVE",
                "maximumMeters": 600000,
                "dateBegin": "2026-12-14",
            },
            {
                "uuid": "shoe-old",
                "displayName": "Retired Trainer",
                "gearTypeName": "Shoes",
                "gearStatusName": "RETIRED",
                "maximumMeters": 700000,
            },
        ],
        gear_stats={"shoe-mega": {"totalDistance": 84500, "totalActivities": 9}},
        exercise_sets={
            999: {
                "activityId": 999,
                "exerciseSets": [
                    {
                        "setType": "ACTIVE",
                        "duration": 42.0,
                        "repetitionCount": 10,
                        "weight": 12000,
                        "exercises": [{"category": "SPLIT_SQUAT", "name": "BULGARIAN_SPLIT_SQUAT", "probability": 90}],
                    }
                ],
            }
        },
    )
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    gear = await ctx.gear.list_gear()
    assert gear["count"] == 1
    assert gear["gear"][0]["total_distance_km"] == 84.5
    assert gear["gear"][0]["wear_pct"] == 14.1

    preview = await ctx.gear.assign_activity_gear(activity_id=101, gear_uuid="shoe-mega", confirm=False)
    assert preview["dry_run"] is True
    assert len(fake.activity_gear.get(101, [])) == 0

    linked = await ctx.gear.assign_activity_gear(activity_id=101, gear_uuid="shoe-mega", confirm=True)
    assert linked["dry_run"] is False
    assert len(fake.activity_gear[101]) == 1

    sets = await ctx.workouts.get_activity_exercise_sets(999)
    assert sets["set_count"] == 1
    assert sets["exercise_sets"][0]["weight_kg"] == 12.0
    assert sets["exercise_sets"][0]["repetition_count"] == 10


async def test_events_courses_pacepro_notes_jetlag_and_push_device_sync(tmp_path: Path) -> None:
    fake = FakeGarminGateway(
        pace_bands=[{"paceBandId": 1, "name": "Buller Gorge 1:55 Neg Split"}],
    )
    ctx = build_container(settings=_make_settings(tmp_path), gateway=fake)

    # Create primary race event (two-step)
    ev_dry = await ctx.events.create_race_event(
        name="Buller Gorge Half Marathon",
        event_date="2027-02-13",
        distance_m=21150,
        goal_time_seconds=6900,
        is_primary=True,
        confirm=False,
    )
    assert ev_dry["dry_run"] is True
    assert fake.primary_event is None

    ev_done = await ctx.events.create_race_event(
        name="Buller Gorge Half Marathon",
        event_date="2027-02-13",
        distance_m=21150,
        goal_time_seconds=6900,
        is_primary=True,
        confirm=True,
    )
    assert ev_done["created"] is True
    listed_ev = await ctx.events.list_race_events()
    assert listed_ev["primary_event"]["name"] == "Buller Gorge Half Marathon"

    # Calendar note
    note_done = await ctx.events.create_calendar_note(
        note_date="2027-02-12",
        name="Carb Load & Drive Westport",
        content="500ml electrolytes + pasta dinner",
        confirm=True,
    )
    assert note_done["created"] is True
    assert len(fake.calendar_notes) == 1

    # Import course file
    course_file = tmp_path / "COURSE_533005181.fit"
    course_file.write_bytes(b".FIT-DUMMY-BYTES")
    c_dry = await ctx.events.import_course(str(course_file), confirm=False)
    assert c_dry["dry_run"] is True
    c_done = await ctx.events.import_course(str(course_file), confirm=True)
    assert c_done["imported"] is True

    courses_pb = await ctx.events.list_courses_and_pacepro()
    assert courses_pb["course_count"] == 1
    assert courses_pb["pace_band_count"] == 1

    # Jet Lag trip
    flight = JetLagFlightSpec(
        origin_location="Christchurch",
        origin_timezone="+13:00",
        origin_timestamp="2027-01-31T17:05:00.00",
        destination_location="Denver",
        destination_timezone="-07:00",
        destination_timestamp="2027-01-31T15:30:00.00",
    )
    trip_done = await ctx.events.create_jetlag_trip(
        start_date="2027-01-31",
        end_date="2027-02-05",
        flights=[flight],
        confirm=True,
    )
    assert trip_done["created"] is True
    trips = await ctx.events.list_jetlag_trips(cdate="2027-02-01")
    assert trips["count"] == 1

    # push_plan with send_to_devices=True queues device sync
    plan = PlanSpec(
        name="Race Week",
        workouts=[
            WorkoutSpec(
                key="tue-sharp",
                name="Sharpener",
                sport="running",
                scheduled_date="2027-02-09",
                steps=[EnduranceStepSpec(kind="interval", duration="20m")],
            )
        ],
    )
    staged = await ctx.workouts.stage_plan(plan, source="mcp")
    pushed = await ctx.workouts.push_plan(staged["plan_id"], source="mcp", send_to_devices=True)
    assert pushed["sent_to_devices"] is True
    assert ("send_scheduled_workouts_to_devices", None) in fake.calls
