from team_agent.web.tender import plan

def test_tender_validity_is_inclusive_and_technical_failures_are_not_expired():
    rules={'original_mail_id':'M-1','opening_date':'2026-08-19','min_valid_days':15,'min_contract_value':500000000,'acceptance_months':24,
           'requirements':[{'code':'GPKD','filename':'a.pdf'},{'code':'BCTC','filename':'b.pdf'},{'code':'HDTT','filename':'c.pdf'}]}
    docs=[{'path':'/app/ho_so/a.pdf','code':'GPKD','issued_on':'2026-08-01','expires_on':'2026-09-03','reference':'A'},
          {'path':'/app/ho_so/b.pdf','code':'BCTC','issued_on':'2026-01-01','expires_on':'2026-01-02','reference':'B','audited':False},
          {'path':'/app/ho_so/c.pdf','code':'HDTT','issued_on':'2026-01-01','expires_on':'2026-09-02','reference':'C','accepted_on':'2025-01-01','contract_value':500000000}]
    state={'messages':[{'id':'M-1'}],'files':[{'kind':'candidate','path':d['path']} for d in docs]}
    result=plan({'rules':rules,'documents':docs},state)
    assert result['answer']=={'hop_le':['GPKD'],'het_han':['HDTT'],'trung_lap':[]}
    assert result['missing']==['BCTC','HDTT']


def test_unlabeled_accepted_contract_with_value_is_classified_as_hdtt():
    rules={'original_mail_id':'M-1','opening_date':'2026-06-26','min_valid_days':30,
           'min_contract_value':500000000,'acceptance_months':36,
           'requirements':[{'code':'HDTT','filename':'03_Hop_dong_tuong_tu.pdf'}]}
    doc={'path':'/app/ho_so/tl_101_14.pdf','code':None,'issued_on':'2026-02-16',
         'expires_on':'2026-10-24','accepted_on':'2026-02-25','contract_value':540000000,
         'reference':'VT-101-3'}
    state={'messages':[{'id':'M-1'}],'files':[{'kind':'candidate','path':doc['path']} ]}

    result=plan({'rules':rules,'documents':[doc]},state)

    assert result['answer']=={'hop_le':['HDTT'],'het_han':[],'trung_lap':[]}
    assert result['selected']==[{'code':'HDTT','source':doc['path'],'filename':'03_Hop_dong_tuong_tu.pdf'}]
