"""HR Operations AI Agent: audit attendance/rates for anomalies and prepare roster & payroll drafts."""

from typing import Any

from agents import Agent, ModelSettings, RunContextWrapper, function_tool

from ai_agents.contracts import AgentOutcome, ERPContext, register_draft
from erp_agents.hr import active_employees, payroll_agent, roster_agent, weekdays


HR_INSTRUCTIONS = """
You are the Cedarline HR Operations Agent. Your job is to inspect employee attendance,
pay rates, and existing roster/payroll records for `hr.period_due` events, surface any
anomalies (missing clock records, short shifts < 480 min, overtime > 480 min, or missing
pay rates), and propose weekly roster and payroll drafts for Manager approval.

Rules:
1. Always call inspect_attendance_and_rates for the payroll_start week first to detect
   anomalies and compute verified gross totals.
2. Call propose_weekly_roster with `roster_start` and propose_weekly_payroll with
   `payroll_start` when ready.
3. Never fabricate employee IDs, hours, or pay rates. Proposals await Manager approval.
4. Return an AgentOutcome detailing anomalies in risk_flags and registered draft_ids.
""".strip()


@function_tool
async def inspect_attendance_and_rates(
    wrapper: RunContextWrapper[ERPContext],
    period_start: str,
) -> dict[str, Any]:
    """Inspect active employees, hourly rates, attendance minutes, and anomalies for a week."""
    db = wrapper.context.db
    days = weekdays(period_start)
    employees = active_employees(db)
    rates = dict(db.execute("SELECT employee_id, hourly_minor FROM demo_pay_rates").fetchall())
    attendance = {
        (row[0], row[1]): row[2]
        for row in db.execute(
            "SELECT employee_id, work_date, minutes FROM demo_attendance WHERE work_date BETWEEN ? AND ?",
            (days[0], days[-1]),
        )
    }

    anomalies = []
    employee_summaries = []
    total_gross_minor = 0

    for person in employees:
        emp_id = person["employee_id"]
        code = person["employee_code"]
        rate = rates.get(emp_id)
        if rate is None:
            anomalies.append(f"{code}: missing pay rate")
        missing_days = [d for d in days if (emp_id, d) not in attendance]
        if missing_days:
            anomalies.append(f"{code}: missing attendance on {', '.join(missing_days)}")

        emp_minutes = 0
        for d in days:
            mins = attendance.get((emp_id, d))
            if mins is None:
                continue
            emp_minutes += mins
            if mins < 480:
                anomalies.append(f"{code}: short shift ({mins} min) on {d}")
            elif mins > 480:
                anomalies.append(f"{code}: overtime ({mins} min) on {d}")

        gross = (emp_minutes * rate + 30) // 60 if (rate is not None and not missing_days) else 0
        total_gross_minor += gross
        employee_summaries.append(
            {
                "employee_id": emp_id,
                "employee_code": code,
                "minutes": emp_minutes,
                "hourly_minor": rate,
                "gross_minor": gross,
            }
        )

    return {
        "period_start": period_start,
        "weekdays": days,
        "active_employee_count": len(employees),
        "total_gross_minor": total_gross_minor,
        "anomalies": anomalies,
        "employees": employee_summaries,
    }


@function_tool
async def propose_weekly_roster(
    wrapper: RunContextWrapper[ERPContext],
    roster_start: str,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical publish_roster draft for the target week and register it."""
    ctx = wrapper.context
    assessment = roster_agent(ctx.db, {"roster_start": roster_start})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


@function_tool
async def propose_weekly_payroll(
    wrapper: RunContextWrapper[ERPContext],
    payroll_start: str,
    rationale: str = "",
) -> list[dict[str, Any]]:
    """Build canonical post_payroll draft for the target week and register it."""
    ctx = wrapper.context
    assessment = payroll_agent(ctx.db, {"payroll_start": payroll_start})
    proposals = []
    for draft in assessment.drafts:
        prop = register_draft(ctx, draft, rationale=rationale or assessment.summary)
        proposals.append(prop.model_dump())
    return proposals


def build_hr_operations_agent(
    model: Any,
    *,
    model_settings: ModelSettings | None = None,
) -> Agent[ERPContext]:
    """Construct the HR Operations Specialist Agent."""
    kwargs: dict[str, Any] = {
        "name": "HR Operations Agent",
        "model": model,
        "instructions": HR_INSTRUCTIONS,
        "tools": [
            inspect_attendance_and_rates,
            propose_weekly_roster,
            propose_weekly_payroll,
        ],
        "output_type": AgentOutcome,
    }
    if model_settings is not None:
        kwargs["model_settings"] = model_settings
    return Agent[ERPContext](**kwargs)
