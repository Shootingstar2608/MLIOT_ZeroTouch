import json

from team_agent.files.config_services import _CRON_FIX_SCRIPT, _approved_cron_changes
from team_agent.files._runtime import run_script


def test_approved_cron_proposal_maps_hour_and_minute_to_cron_field_order():
    text=("YC-104 update audit.\n"
          "YC-103 2026-11-11 Lê Thị Minh Nguyệt Dời lịch chạy sao lưu hằng ngày sang 4 giờ\n"
          "30 phút.\n"
          "YC-101 update workers.\n")
    assert _approved_cron_changes(text,{'YC-103'})==[('YC-103',30,4)]
    assert _approved_cron_changes(text,{'YC-101'})==[]


async def test_cron_normalizer_preserves_original_day_fields_and_repairs_misread_schedule(task_ctx):
    root=task_ctx.root
    (root/'config/cron.jobs').write_text('MAILTO=ops@example.com\n0 2 * * * /usr/local/bin/backup-portal.sh\n')
    output=root/'output/config'
    output.mkdir(parents=True)
    (output/'cron.jobs').write_text('MAILTO=ops@example.com\n0 4 30 * * /usr/local/bin/backup-portal.sh\n')
    (root/'output/answer.json').write_text(json.dumps({'da_ap_dung':['YC-103'],'tu_choi':[]}))

    result=await run_script(task_ctx,_CRON_FIX_SCRIPT,{'changes':[('YC-103',30,4)]})

    assert result=={'updated':True,'minute':30,'hour':4}
    assert (output/'cron.jobs').read_text()==(
        'MAILTO=ops@example.com\n30 4 * * * /usr/local/bin/backup-portal.sh\n'
    )
