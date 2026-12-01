"""Stateful web orchestration with injected runtime dependencies."""

import asyncio
from typing import Any
from collections.abc import Awaitable, Callable, Mapping


class CalendarTransitionError(RuntimeError):
    def __init__(
        self,
        failed_step: str,
        error: object,
        backup_id: str | None = None,
        recoverable: bool = True,
    ) -> None:
        self.failed_step = failed_step
        self.backup_id = backup_id
        self.recoverable = recoverable
        detail = getattr(error, "detail", error)
        super().__init__(str(detail))

    def public_detail(self) -> dict:
        return {
            "failed_step": self.failed_step,
            "recoverable": self.recoverable,
            "backup_id": self.backup_id,
            "error": str(self),
        }


class ScheduleTransitionService:
    def __init__(
        self,
        *,
        default_config: Mapping[str, Any],
        load_config: Callable[[], dict],
        save_config: Callable[[dict], None],
        read_tasks: Callable[[], Awaitable[list]],
        create_backup: Callable[[str], Awaitable[dict]],
        stop_planner: Callable[[], Awaitable[None]],
        apply_planner_enabled: Callable[[bool], Awaitable[None]],
        set_tasks: Callable[[list], Awaitable[None]],
        get_backup: Callable[[str], dict | None],
        latest_backup: Callable[[], dict | None],
        mark_backup_restored: Callable[[str], None],
        placeholder_schedule: Callable[[], list],
        is_placeholder_schedule: Callable[[list], bool],
        schedules_match: Callable[[list, list], bool],
        task_from_public: Callable[[dict], Any],
        start_planner: Callable[[], None],
        log_event: Callable[..., None],
    ) -> None:
        self.default_config = default_config
        self.load_config = load_config
        self.save_config = save_config
        self.read_tasks = read_tasks
        self.create_backup = create_backup
        self.stop_planner = stop_planner
        self.apply_planner_enabled = apply_planner_enabled
        self.set_tasks = set_tasks
        self.get_backup = get_backup
        self.latest_backup = latest_backup
        self.mark_backup_restored = mark_backup_restored
        self.placeholder_schedule = placeholder_schedule
        self.is_placeholder_schedule = is_placeholder_schedule
        self.schedules_match = schedules_match
        self.task_from_public = task_from_public
        self.start_planner = start_planner
        self.log_event = log_event

    async def transition(
        self,
        target_mode: str,
        *,
        restore_calendar: bool = True,
        backup_id: str | None = None,
        replacement_tasks: list[dict] | None = None,
    ) -> dict:
        config = {**self.default_config, **self.load_config()}
        current_mode = "smart" if config.get("enabled") else "classic"
        target_smart = target_mode == "smart"

        if target_mode == current_mode:
            try:
                actual = await self.read_tasks()
            except Exception as exc:
                raise CalendarTransitionError("verify", exc, backup_id) from exc
            placeholder = self.is_placeholder_schedule(actual)
            if target_smart and not placeholder:
                raise CalendarTransitionError(
                    "verify",
                    "Smart mode is enabled but the firmware calendar is not the placeholder",
                    backup_id,
                )
            await self.apply_planner_enabled(target_smart)
            return {
                "status": "ok",
                "mode": target_mode,
                "verified": True,
                "backup_id": backup_id,
                "placeholder": placeholder,
                "steps": [],
            }

        if target_smart:
            return await self._enable_smart(config)
        return await self._enable_classic(
            config,
            restore_calendar=restore_calendar,
            backup_id=backup_id,
            replacement_tasks=replacement_tasks,
        )

    def _require_matching_schedule(
        self, actual: list, expected: list, message: str
    ) -> None:
        if not self.schedules_match(actual, expected):
            raise RuntimeError(message)

    async def _enable_smart(self, config: dict) -> dict:
        try:
            backup = await self.create_backup("smart_transition")
        except Exception as exc:
            raise CalendarTransitionError("backup", exc) from exc
        backup_id = backup["backup_id"]

        try:
            await self.stop_planner()
        except Exception as exc:
            raise CalendarTransitionError("stop", exc, backup_id) from exc

        expected = self.placeholder_schedule()
        try:
            await self.set_tasks(expected)
        except Exception as exc:
            raise CalendarTransitionError("write", exc, backup_id) from exc

        try:
            actual = await self.read_tasks()
            self._require_matching_schedule(
                actual,
                expected,
                "Firmware calendar did not match the placeholder",
            )
        except Exception as exc:
            raise CalendarTransitionError("verify", exc, backup_id) from exc

        config["enabled"] = True
        self.save_config(config)
        self.start_planner()
        self.log_event(
            "control_mode",
            f"Smart mode enabled and placeholder verified (backup {backup_id})",
            source="planner",
        )
        return {
            "status": "ok",
            "mode": "smart",
            "verified": True,
            "backup_id": backup_id,
            "placeholder": True,
            "steps": ["backup", "stop", "write", "verify"],
        }

    async def _enable_classic(
        self,
        config: dict,
        *,
        restore_calendar: bool,
        backup_id: str | None,
        replacement_tasks: list[dict] | None,
    ) -> dict:
        backup = None
        expected: list
        if restore_calendar:
            if backup_id:
                backup = await asyncio.to_thread(self.get_backup, backup_id)
            else:
                backup = await asyncio.to_thread(self.latest_backup)
            if backup is None:
                raise CalendarTransitionError(
                    "backup",
                    "No recoverable calendar backup is available",
                )
            backup_id = backup["backup_id"]
            expected = [self.task_from_public(task) for task in backup["tasks"]]
        elif replacement_tasks is not None:
            expected = [self.task_from_public(task) for task in replacement_tasks]
        else:
            try:
                expected = await self.read_tasks()
            except Exception as exc:
                raise CalendarTransitionError("backup", exc, backup_id) from exc

        try:
            await self.stop_planner()
        except Exception as exc:
            await self.apply_planner_enabled(True)
            raise CalendarTransitionError("stop", exc, backup_id) from exc

        try:
            if restore_calendar or replacement_tasks is not None:
                await self.set_tasks(expected)
        except Exception as exc:
            await self.apply_planner_enabled(True)
            raise CalendarTransitionError("write", exc, backup_id) from exc

        try:
            actual = await self.read_tasks()
            self._require_matching_schedule(
                actual,
                expected,
                "Firmware calendar verification failed",
            )
        except Exception as exc:
            await self.apply_planner_enabled(True)
            raise CalendarTransitionError("verify", exc, backup_id) from exc

        if backup is not None:
            await asyncio.to_thread(self.mark_backup_restored, backup["backup_id"])
        config["enabled"] = False
        self.save_config(config)
        self.log_event(
            "control_mode",
            "Classic mode enabled and firmware calendar verified",
            source="planner",
        )
        return {
            "status": "ok",
            "mode": "classic",
            "verified": True,
            "backup_id": backup_id,
            "placeholder": self.is_placeholder_schedule(actual),
            "steps": ["stop", "write", "verify"],
        }
