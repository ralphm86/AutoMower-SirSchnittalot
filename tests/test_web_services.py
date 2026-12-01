import pytest

from web_services import CalendarTransitionError, ScheduleTransitionService


class ScheduleRuntime:
    def __init__(self, *, enabled=False):
        self.config = {"enabled": enabled}
        self.tasks = [{"id": "original"}]
        self.placeholder = [{"id": "placeholder"}]
        self.calls = []
        self.backups = {}
        self.fail_read = False

    async def read_tasks(self):
        if self.fail_read:
            raise RuntimeError("read-back failed")
        return list(self.tasks)

    async def create_backup(self, reason):
        self.calls.append(("backup", reason))
        backup = {
            "backup_id": "b-1",
            "tasks": [dict(task) for task in self.tasks],
        }
        self.backups[backup["backup_id"]] = backup
        return backup

    async def stop_planner(self):
        self.calls.append("stop")

    async def apply_planner_enabled(self, enabled):
        self.calls.append(("apply", enabled))

    async def set_tasks(self, tasks):
        self.calls.append("write")
        self.tasks = list(tasks)

    def get_backup(self, backup_id):
        return self.backups.get(backup_id)

    def latest_backup(self):
        return self.backups.get("b-1")

    def mark_backup_restored(self, backup_id):
        self.calls.append(("restored", backup_id))

    def service(self):
        return ScheduleTransitionService(
            default_config={"enabled": False},
            load_config=lambda: dict(self.config),
            save_config=self.config.update,
            read_tasks=self.read_tasks,
            create_backup=self.create_backup,
            stop_planner=self.stop_planner,
            apply_planner_enabled=self.apply_planner_enabled,
            set_tasks=self.set_tasks,
            get_backup=self.get_backup,
            latest_backup=self.latest_backup,
            mark_backup_restored=self.mark_backup_restored,
            placeholder_schedule=lambda: list(self.placeholder),
            is_placeholder_schedule=lambda tasks: tasks == self.placeholder,
            schedules_match=lambda actual, expected: actual == expected,
            task_from_public=dict,
            start_planner=lambda: self.calls.append("start"),
            log_event=lambda *args, **kwargs: self.calls.append("event"),
        )


@pytest.mark.asyncio
async def test_smart_transition_persists_only_after_verified_steps():
    runtime = ScheduleRuntime()
    result = await runtime.service().transition("smart")

    assert result["steps"] == ["backup", "stop", "write", "verify"]
    assert runtime.tasks == runtime.placeholder
    assert runtime.config["enabled"] is True
    assert runtime.calls == [
        ("backup", "smart_transition"),
        "stop",
        "write",
        "start",
        "event",
    ]


@pytest.mark.asyncio
async def test_failed_verify_restarts_smart_runtime_without_persisting_classic():
    runtime = ScheduleRuntime(enabled=True)
    runtime.backups["b-1"] = {
        "backup_id": "b-1",
        "tasks": [{"id": "saved"}],
    }
    runtime.fail_read = True

    with pytest.raises(CalendarTransitionError) as exc_info:
        await runtime.service().transition(
            "classic", restore_calendar=True, backup_id="b-1"
        )

    assert exc_info.value.failed_step == "verify"
    assert exc_info.value.backup_id == "b-1"
    assert ("apply", True) in runtime.calls
    assert runtime.config["enabled"] is True


@pytest.mark.asyncio
async def test_classic_restore_marks_only_verified_backup():
    runtime = ScheduleRuntime(enabled=True)
    runtime.backups["b-1"] = {
        "backup_id": "b-1",
        "tasks": [{"id": "saved"}],
    }

    result = await runtime.service().transition(
        "classic", restore_calendar=True, backup_id="b-1"
    )

    assert result["verified"] is True
    assert runtime.tasks == [{"id": "saved"}]
    assert runtime.config["enabled"] is False
    assert ("restored", "b-1") in runtime.calls
