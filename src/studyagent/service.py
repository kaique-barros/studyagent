"""Regras de negócio do core. Toda mudança passa por aqui: valida invariantes, grava e emite evento."""
from __future__ import annotations

import json
import re
import zlib
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Callable

from .auth import KINDS_OF_SCOPE, Actor
from .config import Settings
from .db import tx
from .models import ExtendIn, RecurIn, RecurNoteIn, ProposalIn, RescheduleIn, TaskIn
from .planner import PlanConfig, make_plan, suggest_dayoffs
from .progress import Completion, DaySnap, ProgressConfig, compute as compute_progress
from .schedule import study_due

Clock = Callable[[], datetime]


class Rejected(Exception):
    """A operação viola uma regra; `status` sugere o código HTTP."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


def system_clock() -> datetime:
    return datetime.now().astimezone()


def iso(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def day_key(now: datetime, start_hour: int) -> str:
    return (now - timedelta(hours=start_hour)).date().isoformat()


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(r) if r is not None else None


class Service:
    def __init__(self, conn: sqlite3.Connection, settings: Settings, clock: Clock = system_clock):
        self.conn = conn
        self.settings = settings
        self.clock = clock

    # ---------- util ----------
    def now(self) -> str:
        return iso(self.clock())

    def today(self) -> str:
        return day_key(self.clock(), self.settings.day_start_hour)

    def emit(self, type_: str, payload: dict[str, Any]) -> int:
        cur = self.conn.execute(
            "INSERT INTO event(ts, type, payload) VALUES (?,?,?)",
            (self.now(), type_, json.dumps(payload, ensure_ascii=False, default=str)),
        )
        return int(cur.lastrowid)

    def get_task(self, task_id: int) -> dict[str, Any]:
        t = _row(self.conn.execute("SELECT * FROM task WHERE id=?", (task_id,)).fetchone())
        if t is None:
            raise Rejected("tarefa não encontrada", 404)
        return t

    def _check_dates(self, due: date | None, planned: date | None) -> None:
        today = date.fromisoformat(self.today())
        for name, d in (("due", due), ("planned_for", planned)):
            if d is not None and not (today - timedelta(days=366) <= d <= today + timedelta(days=730)):
                raise Rejected(f"{name} fora da faixa plausível ({d})")

    # ---------- leitura ----------
    def list_tasks(self, status: str | None = None, date_from: str | None = None, date_to: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM task WHERE 1=1", []
        if status:
            sql += " AND status=?"; args.append(status)
        if date_from:
            sql += " AND COALESCE(planned_for, due, '9999') >= ?"; args.append(date_from)
        if date_to:
            sql += " AND COALESCE(planned_for, due, '0000') <= ?"; args.append(date_to)
        sql += " ORDER BY COALESCE(planned_for, due, '9999-12-31'), id"
        return [dict(r) for r in self.conn.execute(sql, args)]

    def summary(self) -> dict[str, Any]:
        today = self.today()
        q = lambda sql, *a: self.conn.execute(sql, a).fetchone()[0]  # noqa: E731
        return {
            "today": today,
            "open_total": q("SELECT COUNT(*) FROM task WHERE status='open'"),
            "open_due_today": q("SELECT COUNT(*) FROM task WHERE status='open' AND COALESCE(planned_for, due)=?", today),
            "overdue": q("SELECT COUNT(*) FROM task WHERE status='open' AND due < ?", today),
            "done_today": self._done_on_day(today),
            "pending_proposals": q("SELECT COUNT(*) FROM proposal WHERE status='pending'"),
            "programmed": q("SELECT COUNT(*) FROM task WHERE status='open'"),
            "programmed_goal": self.settings.programmed_goal,
            "dayoff_today": today in self.dayoffs(),
        }

    def _done_on_day(self, day: str) -> int:
        # o "dia" vira às day_start_hour: conta pelo evento de conclusão (que guarda o `day`)
        n = 0
        for r in self.conn.execute("SELECT payload FROM event WHERE type='task.completed'"):
            if json.loads(r["payload"]).get("day") == day:
                n += 1
        return n

    def events(self, after: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM event WHERE id>? ORDER BY id LIMIT ?", (after, min(limit, 1000))).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "type": r["type"], "payload": json.loads(r["payload"])} for r in rows]

    def list_proposals(self, status: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM proposal", []
        if status:
            sql += " WHERE status=?"; args.append(status)
        sql += " ORDER BY id"
        out = []
        for r in self.conn.execute(sql, args):
            d = dict(r); d["payload"] = json.loads(d["payload"]); out.append(d)
        return out

    # ---------- criar / atualizar tarefas ----------
    def _kind_for(self, actor: Actor, payload: TaskIn) -> str:
        allowed = KINDS_OF_SCOPE.get(actor.scope, set())
        kind = payload.kind or sorted(allowed)[0]
        if kind not in allowed:
            raise Rejected(f"o escopo '{actor.scope}' não pode criar tarefas do tipo '{kind}'", 403)
        return kind

    def create_task(self, actor: Actor, p: TaskIn) -> tuple[dict[str, Any], bool]:
        """Cria (201) ou, se `source_ref` já existe na mesma origem, atualiza (200). Retorna (tarefa, criada)."""
        if not actor.can("tasks:create"):
            raise Rejected("sem permissão para criar tarefas", 403)
        kind = self._kind_for(actor, p)
        self._check_dates(p.due, p.planned_for)
        source = actor.source
        with tx(self.conn):
            existing = None
            if p.source_ref:
                existing = self.conn.execute("SELECT * FROM task WHERE source=? AND source_ref=?", (source, p.source_ref)).fetchone()
            if existing is None:
                now = self.now()
                cur = self.conn.execute(
                    "INSERT INTO task(title, course, due, planned_for, est_minutes, kind, source, source_ref, tag, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (p.title, p.course, _d(p.due), _d(p.planned_for), p.est_minutes, kind, source, p.source_ref, p.tag, now, now),
                )
                task = self.get_task(int(cur.lastrowid))
                self.emit("task.created", {"task_id": task["id"], "title": task["title"], "source": source, "due": task["due"]})
                created = True
            else:
                before = dict(existing)
                task = self._update_from_source(before, p, source)
                created = False
                if task["updated_at"] == before["updated_at"]:
                    return task, False                   # nada mudou: não replaneja
        self._near_due_trigger(task)
        return task, created

    def _update_from_source(self, task: dict[str, Any], p: TaskIn, source: str) -> dict[str, Any]:
        # tarefa já concluída ou descartada não é reaberta pela origem
        if task["status"] != "open":
            return task
        new = {"title": p.title, "course": p.course, "due": _d(p.due), "est_minutes": p.est_minutes, "tag": p.tag}
        if p.planned_for is not None:
            new["planned_for"] = _d(p.planned_for)
        changed = {k: v for k, v in new.items() if task.get(k) != v}
        if not changed:
            return task
        sets = ", ".join(f"{k}=?" for k in changed)
        self.conn.execute(f"UPDATE task SET {sets}, updated_at=? WHERE id=?", (*changed.values(), self.now(), task["id"]))
        self.emit("task.updated", {"task_id": task["id"], "source": source, "changed": {k: {"from": task.get(k), "to": v} for k, v in changed.items()}})
        return self.get_task(task["id"])

    # ---------- concluir ----------
    def complete_task(self, actor: Actor, task_id: int) -> dict[str, Any]:
        if not actor.can("tasks:complete"):
            raise Rejected("sem permissão para concluir tarefas", 403)
        with tx(self.conn):
            task = self.get_task(task_id)
            if task["status"] == "done":
                return task                              # idempotente: não gera evento nem XP de novo
            if task["status"] == "dropped":
                raise Rejected("tarefa descartada não pode ser concluída", 409)
            now = self.clock()
            day = day_key(now, self.settings.day_start_hour)
            late = bool(task["due"]) and task["due"] < day
            spent = task["spent_seconds"] + self._running_seconds(task, now)
            self.conn.execute("UPDATE task SET status='done', done_at=?, updated_at=?, started_at=NULL, spent_seconds=? WHERE id=?",
                              (iso(now), iso(now), spent, task_id))
            self.emit("task.completed", {
                "task_id": task_id, "title": task["title"], "due": task["due"], "tag": task["tag"], "kind": task["kind"],
                "course": task["course"], "day": day, "late": late, "verification": task["verification"],
                "spent_seconds": spent, "note": self._recur_note_for(task["source_ref"])[1],
            })
        self.progress_sync()
        return self.get_task(task_id)

    # ---------- propostas ----------
    def create_proposal(self, actor: Actor, p: ProposalIn) -> dict[str, Any]:
        is_request = actor.can("tasks:request")
        if not (actor.can("proposals:create") or is_request):
            raise Rejected("sem permissão para propor mudanças", 403)
        task_id, task_version, payload = None, None, {}
        if p.kind == "task.create":
            if p.task is None:
                raise Rejected("task.create exige o campo 'task'")
            kind = self._kind_for(actor, p.task)
            self._check_dates(p.task.due, p.task.planned_for)
            payload = {**p.task.model_dump(mode="json"), "kind": kind}
        elif p.kind == "schedule.import":
            if p.schedule is None:
                raise Rejected("schedule.import exige o campo 'schedule'")
            payload = p.schedule.model_dump(mode="json")
        else:
            if p.task_id is None:
                raise Rejected(f"{p.kind} exige 'task_id'")
            task = self.get_task(p.task_id)
            if task["status"] != "open":
                raise Rejected("só tarefas abertas podem mudar", 409)
            task_id, task_version = task["id"], task["updated_at"]
            if p.kind == "task.reschedule":
                r = RescheduleIn(due=p.due, planned_for=p.planned_for, reason=p.reason)
                self._check_dates(r.due, r.planned_for)
                # prazo de tarefa vinda de uma origem externa é da origem: ninguém muda
                if r.due is not None and task["source"] in ("moodle",):
                    raise Rejected("o prazo de tarefas do Moodle vem do Moodle; mude 'planned_for'", 403)
                payload = {"due": _d(r.due), "planned_for": _d(r.planned_for)}
        with tx(self.conn):
            if p.kind == "schedule.import":                 # um cronograma novo da mesma matéria substitui o pendente
                for old in self.list_proposals("pending"):
                    if old["kind"] == "schedule.import" and (old["payload"]["semester"], old["payload"]["key"]) == (payload["semester"], payload["key"]):
                        self.conn.execute("UPDATE proposal SET status='stale', decided_at=?, result='substituída por um cronograma mais novo' WHERE id=?", (self.now(), old["id"]))
            cur = self.conn.execute(
                "INSERT INTO proposal(source, kind, payload, reason, task_id, task_version, created_at) VALUES (?,?,?,?,?,?,?)",
                (actor.source if actor.scope != "user" else "manual", p.kind, json.dumps(payload, ensure_ascii=False), p.reason, task_id, task_version, self.now()),
            )
            pid = int(cur.lastrowid)
            self.emit("proposal.created", {"proposal_id": pid, "kind": p.kind, "task_id": task_id, "source": actor.source, "reason": p.reason})
        return self.get_proposal(pid)

    def get_proposal(self, pid: int) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM proposal WHERE id=?", (pid,)).fetchone()
        if r is None:
            raise Rejected("proposta não encontrada", 404)
        d = dict(r); d["payload"] = json.loads(d["payload"]); return d

    def decide(self, actor: Actor, pid: int, approve: bool) -> dict[str, Any]:
        if not actor.can("proposals:decide"):
            raise Rejected("só o usuário decide propostas", 403)
        with tx(self.conn):
            prop = self.get_proposal(pid)
            if prop["status"] != "pending":
                raise Rejected(f"proposta já está '{prop['status']}'", 409)
            now = self.now()
            if not approve:
                self.conn.execute("UPDATE proposal SET status='rejected', decided_at=? WHERE id=?", (now, pid))
                self.emit("proposal.rejected", {"proposal_id": pid, "kind": prop["kind"], "task_id": prop["task_id"]})
                return self.get_proposal(pid)
            try:
                result = self._apply(prop)
            except Rejected as e:
                # a tarefa mudou desde a proposta (ou ficou inválida): não aplica
                self.conn.execute("UPDATE proposal SET status='stale', decided_at=?, result=? WHERE id=?", (now, str(e), pid))
                self.emit("proposal.stale", {"proposal_id": pid, "reason": str(e)})
                return self.get_proposal(pid)
            self.conn.execute("UPDATE proposal SET status='applied', decided_at=?, result=? WHERE id=?", (now, json.dumps(result), pid))
            self.emit("proposal.approved", {"proposal_id": pid, "kind": prop["kind"], "task_id": result.get("task_id")})
            out = self.get_proposal(pid)
        if prop["kind"] == "task.create" and result.get("task_id"):
            self._near_due_trigger(self.get_task(result["task_id"]))
        elif prop["kind"] == "schedule.import":
            self._replan("cronograma")
        return out

    def _apply(self, prop: dict[str, Any]) -> dict[str, Any]:
        k, payload = prop["kind"], prop["payload"]
        if k == "schedule.import":
            return self._apply_schedule(payload)
        if k == "plan.apply":
            return self._apply_plan(payload)
        if k == "dayoff.add":
            return self._apply_dayoffs(payload)
        if k == "task.create":
            now = self.now()
            self._check_dates(_pd(payload.get("due")), _pd(payload.get("planned_for")))
            ref = payload.get("source_ref")
            if ref and self.conn.execute("SELECT 1 FROM task WHERE source=? AND source_ref=?", (prop["source"], ref)).fetchone():
                raise Rejected("já existe uma tarefa com esse source_ref")
            cur = self.conn.execute(
                "INSERT INTO task(title, course, due, planned_for, est_minutes, kind, source, source_ref, tag, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (payload["title"], payload.get("course"), payload.get("due"), payload.get("planned_for"), payload.get("est_minutes"),
                 payload["kind"], prop["source"], ref, payload.get("tag"), now, now),
            )
            tid = int(cur.lastrowid)
            self.emit("task.created", {"task_id": tid, "title": payload["title"], "source": prop["source"], "due": payload.get("due")})
            return {"task_id": tid}
        task = self.get_task(prop["task_id"])
        if task["status"] != "open" or task["updated_at"] != prop["task_version"]:
            raise Rejected("a tarefa mudou desde a proposta")
        now = self.now()
        if k == "task.reschedule":
            sets, args = [], []
            for f in ("due", "planned_for"):
                if payload.get(f):
                    sets.append(f"{f}=?"); args.append(payload[f])
            self.conn.execute(f"UPDATE task SET {', '.join(sets)}, updated_at=? WHERE id=?", (*args, now, task["id"]))
            self.emit("task.updated", {"task_id": task["id"], "source": "proposal", "changed": {k: v for k, v in payload.items() if v}})
        elif k == "task.drop":
            self.conn.execute("UPDATE task SET status='dropped', updated_at=? WHERE id=?", (now, task["id"]))
            self.emit("task.dropped", {"task_id": task["id"], "title": task["title"]})
        return {"task_id": task["id"]}


    # ---------- feedback do agente ----------
    def add_feedback(self, actor: Actor, kind: str, text: str, data: dict[str, Any] | None) -> int:
        if not actor.can("feedback:create"):
            raise Rejected("sem permissão para publicar feedback", 403)
        with tx(self.conn):
            return self.emit("agent.feedback", {"kind": kind, "text": text, "data": data or {}, "source": actor.source})

    # ---------- folgas ----------
    def dayoffs(self) -> set[str]:
        return {r["date"] for r in self.conn.execute("SELECT date FROM dayoff")}

    def _month_count(self, month: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM dayoff WHERE date LIKE ?", (month + "-%",)).fetchone()[0]

    def _earliest_dayoff(self) -> str:
        return (date.fromisoformat(self.today()) + timedelta(days=self.settings.dayoff_lead_days)).isoformat()

    def _insert_dayoff(self, day: str, source: str) -> bool:
        """Valida e grava; devolve False se já existia. Levanta Rejected se violar uma regra."""
        if day < self._earliest_dayoff():
            raise Rejected(f"folga só pode ser criada com {self.settings.dayoff_lead_days} dia(s) de antecedência (a partir de {self._earliest_dayoff()})")
        if day > (date.fromisoformat(self.today()) + timedelta(days=366)).isoformat():
            raise Rejected("data longe demais")
        if self.conn.execute("SELECT 1 FROM dayoff WHERE date=?", (day,)).fetchone():
            return False
        if self._month_count(day[:7]) >= self.settings.dayoff_max_month:
            raise Rejected(f"máximo de {self.settings.dayoff_max_month} folgas em {day[:7]}", 409)
        self.conn.execute("INSERT INTO dayoff(date, source, created_at) VALUES (?,?,?)", (day, source, self.now()))
        self.emit("dayoff.added", {"date": day, "source": source})
        return True

    def add_dayoff(self, actor: Actor, day: date) -> dict[str, Any]:
        if not actor.can("dayoffs:write"):
            raise Rejected("sem permissão para mudar folgas", 403)
        with tx(self.conn):
            added = self._insert_dayoff(day.isoformat(), "manual")
        if added:
            self._replan("dayoff")
        return {"date": day.isoformat(), "added": added}

    def remove_dayoff(self, actor: Actor, day: date) -> dict[str, Any]:
        if not actor.can("dayoffs:write"):
            raise Rejected("sem permissão para mudar folgas", 403)
        d = day.isoformat()
        with tx(self.conn):
            if not self.conn.execute("SELECT 1 FROM dayoff WHERE date=?", (d,)).fetchone():
                raise Rejected("essa data não é folga", 404)
            if d < self._earliest_dayoff():
                raise Rejected("folga de hoje ou do passado não pode ser removida")
            n = self._month_count(d[:7])
            if n <= self.settings.dayoff_min_month:
                raise Rejected(f"o mês precisa de pelo menos {self.settings.dayoff_min_month} folgas", 409)
            self.conn.execute("DELETE FROM dayoff WHERE date=?", (d,))
            self.emit("dayoff.removed", {"date": d})
        self._replan("dayoff")
        return {"date": d, "removed": True}

    def _apply_dayoffs(self, payload: dict[str, Any]) -> dict[str, Any]:
        added, skipped = [], []
        for d in payload.get("dates", []):
            try:
                if self._insert_dayoff(d, "planner"):
                    added.append(d)
            except Rejected:
                skipped.append(d)
        if not added and skipped:
            raise Rejected("nenhuma das folgas sugeridas pôde ser criada")
        return {"added": added, "skipped": skipped}

    # ---------- planejador ----------
    def _plan_cfg(self) -> PlanConfig:
        s = self.settings
        return PlanConfig(s.daily_target, s.dayoff_target, s.horizon_days, s.programmed_goal)

    def _build_plan(self):
        tasks = self.list_tasks("open")
        return make_plan(tasks, self.dayoffs(), self.today(), self._plan_cfg())

    def plan_preview(self) -> dict[str, Any]:
        plan = self._build_plan()
        out = plan.to_dict()
        out["capacity"] = plan.capacity
        out["load"] = plan.load
        out["dayoff_suggestions"] = suggest_dayoffs(
            self.dayoffs(), self.today(), self.settings.horizon_days, self._earliest_dayoff(),
            self.settings.dayoff_min_month, self.settings.dayoff_max_month)
        return out

    def _get_meta(self, key: str) -> str | None:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def _supersede(self, kind: str, keep_id: int | None = None) -> None:
        self.conn.execute(
            "UPDATE proposal SET status='stale', decided_at=?, result='substituída por um plano mais novo' "
            "WHERE status='pending' AND kind=? AND id IS NOT ?", (self.now(), kind, keep_id))

    def plan_run(self, reason: str = "manual") -> dict[str, Any]:
        """Calcula o plano e o registra como PROPOSTA (nada muda até você aprovar)."""
        created: list[int] = []
        with tx(self.conn):
            today = self.today()
            plan = self._build_plan()
            by_id = {t["id"]: t for t in self.list_tasks("open")}
            moves = [{"task_id": m.task_id, "title": m.title, "from": m.frm, "to": m.to, "task_version": by_id[m.task_id]["updated_at"]}
                     for m in plan.moves]
            sig = json.dumps([[m["task_id"], m["to"]] for m in moves])
            pending = [p for p in self.list_proposals("pending") if p["kind"] == "plan.apply"]
            if not moves:
                self._supersede("plan.apply")
            elif not any(json.dumps([[m["task_id"], m["to"]] for m in p["payload"]["moves"]]) == sig for p in pending):
                self._supersede("plan.apply")
                stats = {k: v for k, v in plan.to_dict().items() if k != "moves"}
                cur = self.conn.execute(
                    "INSERT INTO proposal(source, kind, payload, reason, created_at) VALUES ('planner','plan.apply',?,?,?)",
                    (json.dumps({"moves": moves, "stats": stats}, ensure_ascii=False), f"replanejamento ({reason})", self.now()))
                pid = int(cur.lastrowid); created.append(pid)
                self.emit("plan.proposed", {"proposal_id": pid, "moves": len(moves), "reason": reason,
                                            "overloaded": plan.overloaded, "overdue": plan.overdue})
            dates = suggest_dayoffs(self.dayoffs(), today, self.settings.horizon_days, self._earliest_dayoff(),
                                    self.settings.dayoff_min_month, self.settings.dayoff_max_month)
            pend_d = [p for p in self.list_proposals("pending") if p["kind"] == "dayoff.add"]
            if not dates:
                self._supersede("dayoff.add")
            elif not any(p["payload"].get("dates") == dates for p in pend_d):
                self._supersede("dayoff.add")
                cur = self.conn.execute(
                    "INSERT INTO proposal(source, kind, payload, reason, created_at) VALUES ('planner','dayoff.add',?,?,?)",
                    (json.dumps({"dates": dates}), f"faltam folgas (mínimo {self.settings.dayoff_min_month} por mês)", self.now()))
                pid = int(cur.lastrowid); created.append(pid)
                self.emit("proposal.created", {"proposal_id": pid, "kind": "dayoff.add", "task_id": None, "source": "planner", "reason": "folgas mínimas"})
            self.conn.execute("INSERT INTO meta(key,value) VALUES('last_plan_day',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (today,))
        return {"created_proposals": created, "moves": len(moves), "plan": plan.to_dict(), "dayoff_suggestions": dates}

    def _replan(self, reason: str) -> None:
        if self.settings.planner_enabled:
            self.plan_run(reason)

    def _near_due_trigger(self, task: dict[str, Any]) -> None:
        if task["status"] == "open" and task["due"] and \
                task["due"] <= (date.fromisoformat(self.today()) + timedelta(days=self.settings.near_due_days)).isoformat():
            self._replan("prazo próximo")

    def maybe_daily_plan(self) -> bool:
        """Roda no primeiro boot/checagem do dia."""
        if not self.settings.planner_enabled or self._get_meta("last_plan_day") == self.today():
            return False
        self.plan_run("início do dia")
        return True

    def _apply_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        applied, skipped = [], []
        today = date.fromisoformat(self.today())
        for m in payload["moves"]:
            row = self.conn.execute("SELECT * FROM task WHERE id=?", (m["task_id"],)).fetchone()
            if row is None or row["status"] != "open" or row["updated_at"] != m["task_version"]:
                skipped.append(m["task_id"]); continue
            self._check_dates(None, _pd(m["to"]))
            self.conn.execute("UPDATE task SET planned_for=?, updated_at=? WHERE id=?", (m["to"], self.now(), row["id"]))
            applied.append(m["task_id"])
        if not applied:
            raise Rejected("todas as tarefas do plano mudaram desde a proposta")
        self.emit("plan.applied", {"applied": applied, "skipped": skipped})
        return {"applied": applied, "skipped": skipped}

    # ---------- cronogramas (matérias e aulas) ----------
    def list_courses(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM course ORDER BY semester DESC, key")]

    def calendar(self, date_from: str | None = None, date_to: str | None = None, key: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT s.*, c.key AS course, c.semester FROM session s JOIN course c ON c.id=s.course_id WHERE 1=1")
        args: list[Any] = []
        if date_from:
            sql += " AND s.date >= ?"; args.append(date_from)
        if date_to:
            sql += " AND s.date <= ?"; args.append(date_to)
        if key:
            sql += " AND c.key = ?"; args.append(key)
        sql += " ORDER BY s.date, s.start, c.key"
        out = []
        for r in self.conn.execute(sql, args):
            d = dict(r)
            d["highlight"] = d["kind"] in ("exam", "holiday", "no_class") or bool(d["flag"])
            out.append(d)
        return out

    @staticmethod
    def _study_title(s: dict[str, Any]) -> str:
        t = " ".join((s.get("title") or s.get("topic") or "aula").split()).replace("#", "").replace("@{", "@")
        base = f"Estudar: {t}"
        return base if len(base) <= 200 else base[:197].rstrip() + "..."

    def _ensure_study_task(self, course: dict[str, Any], s: dict[str, Any], first: str, seen: set[str]) -> tuple[int, str]:
        ref = f"{course['semester']}:{course['key']}:" + (str(s["n"]) if s.get("n") is not None else f"d{s['date']}")
        if ref in seen:
            ref += ":" + s["date"]
        seen.add(ref)
        due = study_due(s["date"], first, course["study_lead"], course["study_start"], course["study_k"])
        title = self._study_title(s)
        now = self.now()
        ex = self.conn.execute("SELECT * FROM task WHERE source='schedule' AND source_ref=?", (ref,)).fetchone()
        if ex is None:
            cur = self.conn.execute(
                "INSERT INTO task(title, course, due, kind, source, source_ref, created_at, updated_at) VALUES (?,?,?,'study','schedule',?,?,?)",
                (title, course["key"], due, ref, now, now))
            tid = int(cur.lastrowid)
            self.emit("task.created", {"task_id": tid, "title": title, "source": "schedule", "due": due})
            return tid, "created"
        if ex["status"] == "open" and (ex["title"], ex["due"], ex["course"]) != (title, due, course["key"]):
            self.conn.execute("UPDATE task SET title=?, due=?, course=?, updated_at=? WHERE id=?", (title, due, course["key"], now, ex["id"]))
            self.emit("task.updated", {"task_id": ex["id"], "source": "schedule", "changed": {"due": {"from": ex["due"], "to": due}}})
            return ex["id"], "updated"
        return ex["id"], "same"

    def _apply_schedule(self, p: dict[str, Any]) -> dict[str, Any]:
        now = self.now()
        sem, key = p["semester"], p["key"]
        row = self.conn.execute("SELECT * FROM course WHERE semester=? AND key=?", (sem, key)).fetchone()
        if row is None:
            cur = self.conn.execute(
                "INSERT INTO course(semester, key, code, name, section, professor, source_hash, imported_at) VALUES (?,?,?,?,?,?,?,?)",
                (sem, key, p.get("code"), p.get("name"), p.get("section"), p.get("professor"), p["source_hash"], now))
            cid = int(cur.lastrowid)
        else:
            cid = row["id"]
            self.conn.execute("UPDATE course SET code=?, name=?, section=?, professor=?, source_hash=?, imported_at=? WHERE id=?",
                              (p.get("code"), p.get("name"), p.get("section"), p.get("professor"), p["source_hash"], now, cid))
        course = dict(self.conn.execute("SELECT * FROM course WHERE id=?", (cid,)).fetchone())
        sessions = [dict(s) for s in p["sessions"]]
        classes = [s["date"] for s in sessions if s["kind"] == "class"]
        first = min(classes) if classes else None
        existing = {(r["date"], r["start"]): dict(r) for r in self.conn.execute("SELECT * FROM session WHERE course_id=?", (cid,))}
        seen_keys: set[tuple[str, str]] = set()
        seen_refs: set[str] = set()
        linked: set[int] = set()                                  # tarefas que continuam ligadas a alguma aula (mesmo que a data tenha mudado)
        stats = {"created": 0, "updated": 0, "tasks_created": 0, "tasks_updated": 0, "removed": 0, "tasks_dropped": 0}
        for s in sessions:
            k = (s["date"], s.get("start") or "")
            if k in seen_keys:
                continue
            seen_keys.add(k)
            task_id = None
            old = existing.get(k)
            if s["kind"] == "class" and first:
                task_id, what = self._ensure_study_task(course, s, first, seen_refs)
                linked.add(task_id)
                if what == "created":
                    stats["tasks_created"] += 1
                elif what == "updated":
                    stats["tasks_updated"] += 1
            elif old and old["task_id"] and old["task_id"] not in linked:
                self._drop_open_task(old["task_id"], stats)       # a linha deixou de ser aula: a tarefa aberta cai
            vals = (s.get("n"), s.get("end") or "", s["kind"], s.get("flag"), s["title"], s.get("topic"), s["label"], task_id)
            if old:
                self.conn.execute("UPDATE session SET n=?, end=?, kind=?, flag=?, title=?, topic=?, label=?, task_id=? WHERE id=?", (*vals, old["id"]))
                stats["updated"] += 1
            else:
                self.conn.execute(
                    "INSERT INTO session(course_id, date, start, n, end, kind, flag, title, topic, label, task_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, s["date"], s.get("start") or "", *vals))
                stats["created"] += 1
        for k, old in existing.items():
            if k not in seen_keys:
                if old["task_id"] and old["task_id"] not in linked:
                    self._drop_open_task(old["task_id"], stats)
                self.conn.execute("DELETE FROM session WHERE id=?", (old["id"],))
                stats["removed"] += 1
        self.emit("schedule.imported", {"semester": sem, "key": key, "sessions": len(seen_keys), **stats, "warnings": p.get("warnings", [])[:10]})
        return {"course": key, "semester": sem, "sessions": len(seen_keys), **stats}

    def _drop_open_task(self, task_id: int, stats: dict[str, int]) -> None:
        t = self.conn.execute("SELECT * FROM task WHERE id=?", (task_id,)).fetchone()
        if t and t["status"] == "open":
            self.conn.execute("UPDATE task SET status='dropped', updated_at=? WHERE id=?", (self.now(), task_id))
            self.emit("task.dropped", {"task_id": task_id, "title": t["title"]})
            stats["tasks_dropped"] += 1

    def shift_schedule(self, actor: Actor, semester: str, key: str | None, start: date | None, clear: bool,
                       k: float | None, lead: int | None) -> dict[str, Any]:
        """Adapta os PRAZOS dos estudos (não as aulas): a 1ª aula de cada matéria passa a cair em `start`, mantendo o
        espaçamento (x k). Sem `start`, usa data da aula - folga. Tarefas já concluídas não mudam."""
        if not actor.can("schedule:shift"):
            raise Rejected("só o usuário adapta o plano de estudo", 403)
        changed = []
        with tx(self.conn):
            sql, args = "SELECT * FROM course WHERE semester=?", [semester]
            if key:
                sql += " AND key=?"; args.append(key)
            courses = [dict(r) for r in self.conn.execute(sql, args)]
            if not courses:
                raise Rejected("matéria/semestre não encontrado", 404)
            if start is not None:
                self._check_dates(start, None)
            for c in courses:
                new_start = None if clear else (start.isoformat() if start else c["study_start"])
                new_k = k if k is not None else c["study_k"]
                new_lead = lead if lead is not None else c["study_lead"]
                self.conn.execute("UPDATE course SET study_start=?, study_k=?, study_lead=? WHERE id=?", (new_start, new_k, new_lead, c["id"]))
                c.update(study_start=new_start, study_k=new_k, study_lead=new_lead)
                rows = self.conn.execute(
                    "SELECT s.date, t.id AS tid, t.due, t.status FROM session s JOIN task t ON t.id=s.task_id "
                    "WHERE s.course_id=? AND s.kind='class' ORDER BY s.date", (c["id"],)).fetchall()
                if not rows:
                    continue
                first, n = rows[0]["date"], 0
                for r in rows:
                    due = study_due(r["date"], first, new_lead, new_start, new_k)
                    if r["status"] == "open" and r["due"] != due:
                        self.conn.execute("UPDATE task SET due=?, updated_at=? WHERE id=?", (due, self.now(), r["tid"]))
                        n += 1
                changed.append({"course": c["key"], "tasks_moved": n, "study_start": new_start, "k": new_k, "lead": new_lead})
            self.emit("schedule.shifted", {"semester": semester, "courses": changed})
        self._replan("plano de estudo adaptado")
        return {"semester": semester, "courses": changed}

    # ---------- cronômetro da tarefa (iniciar / pausar) ----------
    @staticmethod
    def _running_seconds(task: dict[str, Any], now: datetime) -> int:
        if not task.get("started_at"):
            return 0
        return max(0, int((now - datetime.fromisoformat(task["started_at"])).total_seconds()))

    def start_task(self, actor: Actor, task_id: int) -> dict[str, Any]:
        """Inicia o cronômetro; só uma tarefa roda por vez (a anterior é pausada). Não mexe em updated_at (não invalida propostas)."""
        if not actor.can("tasks:complete"):
            raise Rejected("sem permissão para iniciar tarefas", 403)
        with tx(self.conn):
            task = self.get_task(task_id)
            if task["status"] != "open":
                raise Rejected("só tarefas abertas podem ser iniciadas", 409)
            if task["started_at"]:
                return task
            now = self.clock()
            for other in self.conn.execute("SELECT * FROM task WHERE started_at IS NOT NULL").fetchall():
                self._pause_row(dict(other), now)
            self.conn.execute("UPDATE task SET started_at=? WHERE id=?", (iso(now), task_id))
            self.emit("task.started", {"task_id": task_id, "title": task["title"]})
            return self.get_task(task_id)

    def _pause_row(self, task: dict[str, Any], now: datetime) -> None:
        spent = task["spent_seconds"] + self._running_seconds(task, now)
        self.conn.execute("UPDATE task SET started_at=NULL, spent_seconds=? WHERE id=?", (spent, task["id"]))
        self.emit("task.paused", {"task_id": task["id"], "title": task["title"], "spent_seconds": spent})

    def pause_task(self, actor: Actor, task_id: int) -> dict[str, Any]:
        if not actor.can("tasks:complete"):
            raise Rejected("sem permissão para pausar tarefas", 403)
        with tx(self.conn):
            task = self.get_task(task_id)
            if task["started_at"]:
                self._pause_row(task, self.clock())
            return self.get_task(task_id)

    # ---------- tarefas recorrentes ----------
    RECUR_HORIZON = 14                              # dias à frente em que as ocorrências já existem como tarefa

    @staticmethod
    def _recur_matches(r: dict[str, Any], day: date) -> bool:
        if day < date.fromisoformat(r["start_date"]) or (r["end_date"] and day > date.fromisoformat(r["end_date"])):
            return False
        if r["every_days"]:
            return (day - date.fromisoformat(r["start_date"])).days % r["every_days"] == 0
        wd = json.loads(r["weekdays"]) if r["weekdays"] else list(range(7))
        return day.weekday() in wd

    def add_recurrence(self, actor: Actor, p: RecurIn) -> dict[str, Any]:
        if not actor.can("recurrence:write"):
            raise Rejected("sem permissão para criar tarefas recorrentes", 403)
        if p.weekdays and p.every_days:
            raise Rejected("use dias da semana OU a cada N dias, não os dois", 422)
        if bool(p.time_start) != bool(p.time_end):
            raise Rejected("informe o horário de início e de fim juntos", 422)
        if p.time_start and p.time_end <= p.time_start:
            raise Rejected("o fim precisa ser depois do início", 422)
        start = p.start or date.fromisoformat(self.today())
        if p.until and p.until < start:
            raise Rejected("o fim da recorrência é antes do início", 422)
        minutes = p.est_minutes
        if minutes is None and p.time_start:
            (a, b) = (int(p.time_start[:2]) * 60 + int(p.time_start[3:]), int(p.time_end[:2]) * 60 + int(p.time_end[3:]))
            minutes = b - a
        with tx(self.conn):
            cur = self.conn.execute(
                "INSERT INTO recurrence(title, course, tag, est_minutes, weekdays, every_days, start_date, end_date, time_start, time_end, note, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (p.title, p.course, p.tag, minutes, json.dumps(p.weekdays) if p.weekdays else None, p.every_days,
                 start.isoformat(), _d(p.until), p.time_start, p.time_end, p.note, self.now()))
            rid = int(cur.lastrowid)
            self.emit("recurrence.created", {"recurrence_id": rid, "title": p.title})
        self.materialize_recurrences()
        return self.get_recurrence(rid)

    def get_recurrence(self, rid: int) -> dict[str, Any]:
        r = self.conn.execute("SELECT * FROM recurrence WHERE id=?", (rid,)).fetchone()
        if r is None:
            raise Rejected("recorrência não encontrada", 404)
        return self._recur_out(dict(r))

    @staticmethod
    def _recur_out(r: dict[str, Any]) -> dict[str, Any]:
        r["weekdays"] = json.loads(r["weekdays"]) if r["weekdays"] else None
        return r

    def set_recurrence_note(self, actor: Actor, rid: int, note: str | None) -> dict[str, Any]:
        """Muda o "status" da recorrência (aparece sob o título das ocorrências, inclusive a de hoje)."""
        if not actor.can("recurrence:write"):
            raise Rejected("sem permissão para mudar tarefas recorrentes", 403)
        with tx(self.conn):
            self.get_recurrence(rid)
            self.conn.execute("UPDATE recurrence SET note=? WHERE id=?", (note, rid))
            self.emit("recurrence.updated", {"recurrence_id": rid, "note": note})
        return self.get_recurrence(rid)

    def _recur_note_for(self, source_ref: str | None) -> tuple[int | None, str | None]:
        m = re.match(r"rec:(\d+):", source_ref or "")
        if not m:
            return None, None
        r = self.conn.execute("SELECT note FROM recurrence WHERE id=?", (int(m.group(1)),)).fetchone()
        return int(m.group(1)), (r["note"] if r else None)

    def list_recurrences(self) -> list[dict[str, Any]]:
        return [self._recur_out(dict(r)) for r in self.conn.execute("SELECT * FROM recurrence ORDER BY id")]

    def remove_recurrence(self, actor: Actor, rid: int) -> dict[str, Any]:
        """Apaga a regra e as ocorrências ainda abertas de amanhã em diante (as de hoje e as feitas ficam)."""
        if not actor.can("recurrence:write"):
            raise Rejected("sem permissão para mudar tarefas recorrentes", 403)
        today = self.today()
        stats = {"tasks_dropped": 0}
        with tx(self.conn):
            r = self.get_recurrence(rid)
            for t in self.conn.execute("SELECT id FROM task WHERE source='manual' AND source_ref LIKE ? AND status='open' AND due > ?",
                                       (f"rec:{rid}:%", today)).fetchall():
                self._drop_open_task(t["id"], stats)
            self.conn.execute("DELETE FROM recurrence WHERE id=?", (rid,))
            self.emit("recurrence.removed", {"recurrence_id": rid, "title": r["title"]})
        self._replan("recorrência removida")
        return {"removed": rid, **stats}

    def materialize_recurrences(self) -> int:
        """Cria as ocorrências dos próximos dias (idempotente: `rec:<id>:<dia>`; apagada ou feita, não volta)."""
        today = date.fromisoformat(self.today())
        made = 0
        with tx(self.conn):
            for r in self.list_recurrences():
                r_ = dict(r, weekdays=json.dumps(r["weekdays"]) if r["weekdays"] else None)
                for i in range(self.RECUR_HORIZON + 1):
                    day = today + timedelta(days=i)
                    if not self._recur_matches(r_, day):
                        continue
                    ref = f"rec:{r['id']}:{day.isoformat()}"
                    if self.conn.execute("SELECT 1 FROM task WHERE source='manual' AND source_ref=?", (ref,)).fetchone():
                        continue
                    now = self.now()
                    cur = self.conn.execute(
                        "INSERT INTO task(title, course, due, planned_for, est_minutes, kind, source, source_ref, tag, created_at, updated_at)"
                        " VALUES (?,?,?,?,?, 'manual', 'manual', ?, ?, ?, ?)",     # planned_for = dia: fica fixa no dia da recorrência
                        (r["title"], r["course"], day.isoformat(), day.isoformat(), r["est_minutes"], ref, r["tag"], now, now))
                    self.emit("task.created", {"task_id": int(cur.lastrowid), "title": r["title"], "source": "recurrence", "due": day.isoformat()})
                    made += 1
        return made

    def recurrence_blocks(self, today: str, before: int = 31, after: int = 60) -> list[dict[str, Any]]:
        """Blocos de horário das recorrências (ex.: idiomas 19h-21h) para a linha do tempo do dia, como se fossem sessões."""
        t0 = date.fromisoformat(today)
        out = []
        for r in self.list_recurrences():
            if not r["time_start"]:
                continue
            r_ = dict(r, weekdays=json.dumps(r["weekdays"]) if r["weekdays"] else None)
            for i in range(-before, after + 1):
                day = t0 + timedelta(days=i)
                if self._recur_matches(r_, day):
                    out.append({"date": day.isoformat(), "start": r["time_start"], "end": r["time_end"], "label": r["title"],
                                "kind": "block", "course": r["course"], "flag": None, "highlight": False, "recurrence": r["id"],
                                "note": r["note"]})
        return out

    def extend_due(self, actor: Actor, p: ExtendIn) -> dict[str, Any]:
        """Decisão do usuário de dar mais prazo (ou adiantar, com days < 0): soma `days` ao prazo (e ao dia planejado, se já havia) das tarefas ABERTAS
        que casam com o filtro. Recorrências (um por dia) e tarefas concluídas não mudam."""
        if not actor.can("schedule:shift"):
            raise Rejected("só o usuário muda prazos", 403)
        if not (p.courses or p.refs or p.all):
            raise Rejected("diga quais tarefas (courses/refs) ou use all", 422)
        rows = self.conn.execute("SELECT * FROM task WHERE status='open' AND due IS NOT NULL AND COALESCE(source_ref,'') NOT LIKE 'rec:%'").fetchall()
        picked = [r for r in rows
                  if p.all or (p.courses and r["course"] in p.courses) or (p.refs and (r["source_ref"] or "").startswith(p.refs))]
        moved, skipped = [], []
        today = date.fromisoformat(self.today())
        with tx(self.conn):
            for r in picked:
                due = date.fromisoformat(r["due"]) + timedelta(days=p.days)
                if p.days < 0 and due < today:
                    skipped.append(r["id"])         # adiantar nunca deixa uma tarefa atrasada de propósito
                    continue
                planned = date.fromisoformat(r["planned_for"]) + timedelta(days=p.days) if r["planned_for"] else None
                if planned is not None and p.days < 0:
                    planned = max(planned, min(today, due)) if planned < today else planned
                self._check_dates(due, planned)
                self.conn.execute("UPDATE task SET due=?, planned_for=?, updated_at=? WHERE id=?",
                                  (due.isoformat(), planned.isoformat() if planned else None, self.now(), r["id"]))
                self.emit("task.updated", {"task_id": r["id"], "source": actor.source,
                                           "changed": {"due": due.isoformat(), "planned_for": _d(planned)}})
                moved.append(r["id"])
        if moved:
            self._replan("prazos estendidos")
        return {"days": p.days, "moved": len(moved), "skipped": len(skipped), "task_ids": moved, "skipped_ids": skipped}

    # ---------- reprogramar (só planned_for; o prazo é fixo) ----------
    def plan_task(self, actor: Actor, task_id: int, planned_for: str) -> dict[str, Any]:
        """Ação direta do estudante: muda só o dia planejado. Precisa ser depois de hoje e nunca depois do prazo."""
        if not actor.can("tasks:complete"):
            raise Rejected("sem permissão para reprogramar tarefas", 403)
        try:
            day = date.fromisoformat(planned_for)
        except ValueError:
            raise Rejected("data inválida (use aaaa-mm-dd)", 422)
        today = self.today()
        with tx(self.conn):
            task = self.get_task(task_id)
            if task["status"] != "open":
                raise Rejected("só tarefas abertas podem ser reprogramadas", 409)
            if day.isoformat() <= today:
                raise Rejected("escolha um dia depois de hoje", 422)
            if task["due"] and day.isoformat() > task["due"]:
                raise Rejected(f"o prazo é fixo ({task['due']}): não dá para planejar depois dele", 422)
            now = self.now()
            self.conn.execute("UPDATE task SET planned_for=?, updated_at=? WHERE id=?", (day.isoformat(), now, task_id))
            self.emit("task.updated", {"task_id": task_id, "source": actor.source, "changed": {"planned_for": day.isoformat()}})
        self.progress_sync()
        return self.get_task(task_id)

    def _plan_options(self, task: dict[str, Any], today: str, loads: dict[str, int], dayoffs: set[str], horizon: int = 14) -> list[dict[str, Any]]:
        t0 = date.fromisoformat(today)
        last = min(t0 + timedelta(days=horizon), date.fromisoformat(task["due"])) if task["due"] else t0 + timedelta(days=horizon)
        out, d = [], t0 + timedelta(days=1)
        while d <= last:
            k = d.isoformat()
            out.append({"day": k, "count": loads.get(k, 0), "dayoff": k in dayoffs})
            d += timedelta(days=1)
        return out

    # ---------- progresso (XP, nível, streak, freezes) ----------
    def _progress_cfg(self) -> ProgressConfig:
        s = self.settings
        return ProgressConfig(daily_min=s.daily_target, dayoff_min=s.dayoff_target, programmed_goal=s.programmed_goal)

    def progress_sync(self) -> None:
        """Atualiza a foto do dia de hoje (tarefas marcadas, programadas, folga). A última foto antes das 04:00 fecha o dia."""
        today = self.today()
        with tx(self.conn):
            scheduled = [r["id"] for r in self.conn.execute(
                "SELECT id FROM task WHERE status != 'dropped' AND (planned_for = ? OR (planned_for IS NULL AND due = ?)) ORDER BY id",
                (today, today))]
            programmed = self.conn.execute("SELECT COUNT(*) FROM task WHERE status='open'").fetchone()[0] + self._done_on_day(today)
            self.conn.execute(
                "INSERT INTO day_snap(day, scheduled, programmed, dayoff, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET scheduled=excluded.scheduled, programmed=excluded.programmed, "
                "dayoff=excluded.dayoff, updated_at=excluded.updated_at",
                (today, json.dumps(scheduled), programmed, int(today in self.dayoffs()), self.now()))

    def progress(self) -> dict[str, Any]:
        self.progress_sync()
        comps = []
        for r in self.conn.execute("SELECT payload FROM event WHERE type='task.completed' ORDER BY id"):
            p = json.loads(r["payload"])
            comps.append(Completion(p["task_id"], p["day"], bool(p.get("late"))))
        snaps = [DaySnap(r["day"], tuple(json.loads(r["scheduled"])), r["programmed"], bool(r["dayoff"]))
                 for r in self.conn.execute("SELECT * FROM day_snap ORDER BY day")]
        return compute_progress(comps, snaps, self.today(), self._progress_cfg())

    # ---------- visão para o shell (uma chamada só) ----------
    def snapshot(self, days_before: int = 400, days_after: int = 400) -> dict[str, Any]:
        today = self.today()
        t0 = date.fromisoformat(today)
        iso_ = lambda n: (t0 + timedelta(days=n)).isoformat()  # noqa: E731
        courses = self.list_courses()
        course_idx = {c["key"]: i for i, c in enumerate(sorted(courses, key=lambda c: c["id"]))}
        names = {c["key"]: (c["name"] or c["key"]) for c in courses}
        # matérias sem cronograma (projetos próprios, cursos extras) também ganham cor: índice estável pelo nome
        for r in self.conn.execute("SELECT DISTINCT course FROM task WHERE course IS NOT NULL AND status != 'dropped'"):
            if r["course"] not in course_idx:
                course_idx[r["course"]] = len(courses) + zlib.crc32(r["course"].encode()) % 24
                names[r["course"]] = r["course"]

        notes = {r["id"]: r["note"] for r in self.list_recurrences()}

        def ui(t: dict[str, Any]) -> dict[str, Any]:
            day = t["planned_for"] or t["due"]
            rid = self._recur_note_for(t["source_ref"])[0]
            running = self._running_seconds(t, self.clock())
            return {
                "id": t["id"], "title": t["title"], "course": t["course"], "course_name": names.get(t["course"] or ""),
                "course_idx": course_idx.get(t["course"] or ""), "kind": t["kind"], "source": t["source"], "status": t["status"],
                "due": t["due"], "planned_for": t["planned_for"], "day": day,
                "late": bool(t["due"]) and t["due"] < today and t["status"] == "open",
                "delivery": bool(t["due"]) and (t["kind"] == "moodle" or t["tag"] == "entrega"),   # entrega: Moodle, ou tag "entrega" (duas fitas)
                "recurrence": rid, "note": notes.get(rid) if rid else None,
                "running": bool(t["started_at"]), "spent_seconds": t["spent_seconds"] + running, "est_minutes": t["est_minutes"],
            }

        open_ = [ui(t) for t in self.list_tasks("open")]
        loads: dict[str, int] = {}
        for t in open_:
            if t["day"]:
                loads[t["day"]] = loads.get(t["day"], 0) + 1
        offs = self.dayoffs()
        for t in open_:
            t["options"] = self._plan_options(t, today, loads, offs) if t["day"] is not None and t["day"] <= today else []
        buckets: dict[str, list[dict[str, Any]]] = {"today": [], "tomorrow": [], "week": [], "fifteen": [], "later": [], "undated": []}
        for t in open_:
            d = t["day"]
            key = ("undated" if d is None else "today" if d <= today else "tomorrow" if d <= iso_(1)
                   else "week" if d <= iso_(7) else "fifteen" if d <= iso_(15) else "later")
            buckets[key].append(t)
        done_today = [ui(dict(r)) for r in self.conn.execute("SELECT * FROM task WHERE status='done' AND substr(done_at,1,10) >= ? ORDER BY done_at", (iso_(-1),))]
        done_today = [t for t in done_today if self._done_day_of(t["id"]) == today]

        cal = self.calendar(iso_(-days_before), iso_(days_after))
        for b in self.recurrence_blocks(today):
            if b["course"] and b["course"] not in course_idx:
                course_idx[b["course"]] = len(courses) + zlib.crc32(b["course"].encode()) % 24
            b["course_idx"] = course_idx.get(b["course"] or "")
            cal.append(b)
        cal.sort(key=lambda x: (x["date"], x["start"] or ""))
        dots: dict[str, list[dict[str, Any]]] = {}
        for t in open_:
            if t["day"] and iso_(-days_before) <= t["day"] <= iso_(days_after):
                dots.setdefault(t["day"], []).append({"course_idx": t["course_idx"], "kind": t["kind"], "delivery": t["delivery"]})
        active = next((t for t in open_ if t["running"]), None)
        return {
            "today": today, "now": self.now(), "last_event": self.conn.execute("SELECT COALESCE(MAX(id),0) FROM event").fetchone()[0],
            "progress": self.progress(), "summary": self.summary(),
            "tasks": buckets, "done_today": done_today, "active": active, "task_dots": dots,
            "courses": [{"key": c["key"], "name": c["name"] or c["key"], "idx": course_idx[c["key"]]} for c in courses],
            "calendar": cal,
            "today_timed": [s for s in cal if s["date"] == today and s["start"]],
            "today_allday": [s for s in cal if s["date"] == today and not s["start"]],
            "dayoffs": sorted(d for d in self.dayoffs() if iso_(-days_before) <= d <= iso_(days_after)),
        }

    def _done_day_of(self, task_id: int) -> str | None:
        r = self.conn.execute("SELECT payload FROM event WHERE type='task.completed' AND json_extract(payload,'$.task_id')=? ORDER BY id LIMIT 1", (task_id,)).fetchone()
        return json.loads(r["payload"])["day"] if r else None


def _d(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _pd(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None
