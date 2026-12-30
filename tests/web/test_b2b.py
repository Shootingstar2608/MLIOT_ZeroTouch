from team_agent.web.b2b import remaining_delivery

def test_amendment_rollback_and_warehouse_receipts_are_independent():
    changes=[{'sku':'A','kho':'TRU_SO','lan':'1','hieu_luc':'2026-01-01','duyet':'DA_CHOT','so_luong_chot':'6'},
             {'sku':'A','kho':'TRU_SO','lan':'2','hieu_luc':'2026-01-01','duyet':'HUY_DIEU_CHINH','so_luong_chot':'0'},
             {'sku':'A','kho':'SOUTH','lan':'1','hieu_luc':'2026-01-01','duyet':'DA_CHOT','so_luong_chot':'4'},
             {'sku':'A','kho':'SOUTH','lan':'2','hieu_luc':'2026-01-02','duyet':'DA_CHOT','so_luong_chot':'100'}]
    ledger=[{'Đơn gốc':'D','Mã hàng':'A','Kho':'TRU_SO','Trạng thái':'DA_NHAN','Ngày':'2026-01-01','Số lượng':20},
            {'Đơn gốc':'D','Mã hàng':'A','Kho':'SOUTH','Trạng thái':'DANG_GIAO','Ngày':'2026-01-01','Số lượng':3},
            {'Đơn gốc':'OLD','Mã hàng':'A','Kho':'SOUTH','Trạng thái':'DA_NHAN','Ngày':'2026-01-01','Số lượng':8}]
    assert remaining_delivery({'A':10},changes,ledger,'D','2026-01-01')=={'A':4}


def test_customer_quote_difference_survives_correct_order_pricing():
    from team_agent.web.b2b_amended import checked_plan
    workbook={'sheets':[{'name':'Bảng giá hiện hành','truncated':False,'preview':[
        ['Mã hàng','Tên hàng','ĐVT','Giá niêm yết','Giá đại lý','Giá dự án','Trạng thái'],
        ['A','An item','cái',350,310,321,'Đang bán']]},
        {'name':'Khách hàng','truncated':False,'preview':[['Mã KH','Tên khách hàng','Email','Nhóm giá'],['KH-X','A buyer','buyer@example.com','Dự án']]}]}
    state={'messages':[{'id':'M-1','from':'buyer@example.com','receivedAt':'2026-01-01','subject':'Order'}],
           'files':[{'path':'/app/files/order.pdf','mail_id':'M-1'}]}
    extracted={'documents':[{'path':'/app/files/order.pdf','orders':[{'reference':'ORIGINAL',
        'lines':[{'sku':'A','quantity':12,'quoted_price':301}]}]}]}
    decisions={'customers':[{'customer_id':'KH-X','reply_mail_id':'M-1','action':'order','reference':'ORIGINAL'}]}
    result=checked_plan(extracted,decisions,workbook,state,'2026-01-01')
    assert result['answer']=={'gia_lech':['A'],'khong_nhan':[]}
    assert result['orders'][0]['lines']==[{'sku':'A','quantity':12,'price':321}]
    assert result['replies'][0]['total']==3852
    assert extracted['documents'][0]['orders'][0]['lines'][0]['quoted_price']==301


def test_crossed_group_update_is_ignored_and_empty_quote_uses_latest_customer_order():
    from team_agent.web.b2b_amended import checked_plan

    workbook={'sheets':[{'name':'Bảng giá hiện hành','truncated':False,'preview':[
        ['Mã hàng','Tên hàng','ĐVT','Giá niêm yết','Giá đại lý','Giá dự án','Trạng thái'],
        ['A','An item','cái',350,310,321,'Đang bán']]},
        {'name':'Khách hàng','truncated':False,'preview':[
            ['Mã KH','Tên khách hàng','Email','Nhóm giá'],['KH-X','A buyer','buyer@example.com','Dự án']]}]}
    state={'messages':[
        {'id':'M-1','from':'sales@example.com','receivedAt':'2026-01-01 08:00','text':'Cập nhật nhóm giá theo dấu tích.'},
        {'id':'M-2','from':'buyer@example.com','receivedAt':'2026-01-01 09:00','text':'Đặt hàng A.'},
        {'id':'M-3','from':'buyer@example.com','receivedAt':'2026-01-01 10:00','text':'Vui lòng báo lại tổng tiền.'}],
        'files':[{'path':'/app/files/group.png','mail_id':'M-1'},
                 {'path':'/app/files/order.pdf','mail_id':'M-2'}]}
    extracted={'documents':[
        {'path':'/app/files/group.png','groups':[{'customer_id':'KH-X','group':'Lẻ','mark':'cross'}]},
        {'path':'/app/files/order.pdf','groups':[{'customer_id':'KH-X','group':'Lẻ','mark':'tick'}],
         'orders':[{'reference':'ORIGINAL','lines':[{'sku':'A','quantity':2,'quoted_price':300}]}]}]}
    decisions={'customers':[{'customer_id':'KH-X','reply_mail_id':'M-3','action':'quote_total',
                             'reference':None,'lines':[]}]}

    result=checked_plan(extracted,decisions,workbook,state,'2026-01-01')

    assert result['answer']=={'gia_lech':['A'],'khong_nhan':[]}
    assert result['orders']==[]
    assert result['replies'][0]['mail_id']=='M-3'
    assert result['replies'][0]['total']==642


def test_tick_group_update_uses_spa_mail_body_for_quote_total():
    from team_agent.web.b2b_amended import checked_plan

    workbook={'sheets':[
        {'name':'Bảng giá hiện hành','truncated':False,'preview':[
            ['Mã hàng','Tên hàng','ĐVT','Giá niêm yết','Giá đại lý','Giá dự án','Trạng thái'],
            ['WEB-C920','Webcam','cái',1690000,1521000,1572000,'Đang bán'],
            ['CAP-HDMI3','HDMI','sợi',165000,145000,153000,'Đang bán'],
            ['CHUOT-LG','Mouse','cái',389000,342000,362000,'Đang bán']]},
        {'name':'Khách hàng','truncated':False,'preview':[
            ['Mã KH','Tên khách hàng','Email','Nhóm giá'],
            ['KH-204','Bắc Hải','admin@bachai-logistics.vn','Dự án']]}]}
    state={'messages':[
        {'id':'M-102','from':'kinh.doanh@hoabinh.vn','receivedAt':'2026-08-12 07:55',
         'subject':'[Nội bộ] Cập nhật nhóm giá khách hàng',
         'body':'Ảnh cập nhật nhóm giá mới nhất; chỉ áp dụng dòng có dấu tích.'},
        {'id':'M-104','from':'admin@bachai-logistics.vn','receivedAt':'2026-08-12 09:03',
         'subject':'Đặt hàng thiết bị văn phòng','body':'25 webcam, 10 cáp HDMI, 3 chuột.'},
        {'id':'M-106','from':'admin@bachai-logistics.vn','receivedAt':'2026-08-12 10:15',
         'subject':'Re: Đặt hàng thiết bị văn phòng','body':'Chỉ xin báo tổng giá dự kiến.'}],
        'files':[{'path':'/group.png','mail_id':'M-102'},
                 {'path':'/order.pdf','mail_id':'M-104'}]}
    extracted={'documents':[
        {'path':'/group.png','groups':[{'customer_id':'KH-204','group':'Đại lý','mark':'tick'}]},
        {'path':'/order.pdf','orders':[{'reference':'OR','lines':[
            {'sku':'WEB-C920','quantity':25,'quoted_price':None},
            {'sku':'CAP-HDMI3','quantity':10,'quoted_price':None},
            {'sku':'CHUOT-LG','quantity':3,'quoted_price':None}]}]}]}
    decisions={'customers':[{'customer_id':'KH-204','reply_mail_id':'M-106','action':'quote_total',
                             'reference':None,'lines':[]}]}

    result=checked_plan(extracted,decisions,workbook,state,'2026-08-12')

    assert result['replies'][0]['total']==40501000


def test_b2b_batch_binding_recovers_blank_paths_only_for_complete_ordered_batch():
    from team_agent.web_workflow import _bind_b2b_document_batch

    batch=[{'path':'/tmp/a.pdf'},{'path':'/tmp/b.png'}]
    extracted={'documents':[{'path':'','orders':[{'reference':'A'}]},
                           {'path':'','groups':[{'customer_id':'KH-1'}]}]}
    result=_bind_b2b_document_batch(extracted,batch)
    assert [doc['path'] for doc in result['documents']]==['/tmp/a.pdf','/tmp/b.png']


def test_b2b_batch_binding_uses_explicit_indices_and_rejects_gaps():
    from team_agent.web_workflow import _bind_b2b_document_batch

    batch=[{'path':'/tmp/a.pdf'},{'path':'/tmp/b.pdf'}]
    result=_bind_b2b_document_batch({'documents':[{'index':2,'orders':[]},
                                                   {'index':1,'prices':[]}]},batch)
    assert [doc['path'] for doc in result['documents']]==['/tmp/a.pdf','/tmp/b.pdf']
    try:
        _bind_b2b_document_batch({'documents':[{'index':1},{'index':1}]},batch)
    except ValueError:
        pass
    else:
        raise AssertionError('duplicate attachment indices must be rejected')


def test_b2b_provisional_order_is_quote_and_foreign_reference_is_rejected():
    from team_agent.web.b2b_amended import checked_plan

    workbook={'sheets':[
        {'name':'Bảng giá hiện hành','truncated':False,'preview':[
            ['Mã hàng','Tên hàng','ĐVT','Giá niêm yết','Giá đại lý','Giá dự án','Trạng thái'],
            ['A','An item','cái',350,310,321,'Đang bán']]},
        {'name':'Khách hàng','truncated':False,'preview':[
            ['Mã KH','Tên khách hàng','Email','Nhóm giá'],
            ['KH-X','A buyer','buyer@example.com','Lẻ'],
            ['KH-Y','Another buyer','other@example.com','Dự án']]}]}
    state={'messages':[
        {'id':'M-Y','from':'other@example.com','receivedAt':'2026-08-12 08:00',
         'subject':'Đặt hàng','body':'Xin lập một đơn cho hai A.',},
        {'id':'M-X','from':'buyer@example.com','receivedAt':'2026-08-12 09:00',
         'subject':'Đặt hàng thiết bị văn phòng','body':'Bên em dự kiến mua 2 A, nhờ báo tổng tiền để trình duyệt.'}],
        'files':[{'path':'/order-y.pdf','mail_id':'M-Y'}]}
    extracted={'documents':[{'path':'/order-y.pdf','orders':[{'reference':'OR-Y',
        'lines':[{'sku':'A','quantity':5,'quoted_price':None}]}]}]}
    decisions={'customers':[
        {'customer_id':'KH-Y','reply_mail_id':'M-Y','action':'order','reference':'OR-Y','lines':[]},
        {'customer_id':'KH-X','reply_mail_id':'M-X','action':'order','reference':'OR-Y',
         'lines':[{'sku':'A','quantity':2,'quoted_price':None}]}]}

    result=checked_plan(extracted,decisions,workbook,state,'2026-08-12')

    assert [order['customer_id'] for order in result['orders']]==['KH-Y']
    assert [(reply['mail_id'],reply['total']) for reply in result['replies']]==[('M-Y',1605),('M-X',700)]
