from team_agent.files._runtime import run_script
from team_agent.files.payroll import _SCRIPT


async def test_payroll_writes_numeric_total_after_probation_rounding(task_ctx):
    import pytest
    openpyxl = pytest.importorskip("openpyxl")

    book = openpyxl.Workbook()
    attendance = book.active
    attendance.title = "Chấm công"
    attendance.append(["Mã NV", "Họ tên", "Chức danh", "Loại hợp đồng", "Lương cơ bản",
                       "Số người phụ thuộc", *range(1, 32), "Số lần đi muộn"])
    attendance.append(["Lịch"])
    attendance.append(["NV01", "Nguyễn An", "Nhân viên", "Thử việc", 8_800_000, 0,
                       None, "X", *([None] * 29), 3])
    overtime = book.create_sheet("Làm thêm giờ")
    overtime.append(["Mã NV", "Họ tên", *range(1, 32)])
    overtime.append(["Lịch"])
    overtime.append(["NV01", "Nguyễn An", 2])
    book.create_sheet("Thông tin").append(["Bảng chấm công tháng", "01/2026"])
    source = task_ctx.root / "files/cham_cong.xlsx"
    book.save(source)
    before = source.read_bytes()
    policy = {"holidays": [[1, 1]], "hours_per_day": 8, "overtime_rates": [150, 200, 300],
              "probation_rate": 85, "meal": 40_000, "responsibility": 1_000_000,
              "responsibility_threshold": 50, "free_late": 2, "late_charge": 50_000,
              "insurance": "10.5", "probation_tax_rate": 10, "probation_tax_floor": 2_000_000,
              "personal_deduction": 15_500_000, "dependent_deduction": 6_200_000,
              "brackets": [[None, 5]]}
    assert await run_script(task_ctx, _SCRIPT, {"month": "01/2026", "policy": policy}) == {
        "employees": 1, "month": "01/2026",
    }
    output = openpyxl.load_workbook(task_ctx.root / "output/bang_luong.xlsx", data_only=True)
    assert list(output.active.values)[1] == ("NV01", 680_000, 255_000, 40_000, 50_000, 925_000)
    assert source.read_bytes() == before
