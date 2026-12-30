import pytest
from team_agent.web.matching import invoice,load_pos,decide

PO='''ĐƠN ĐẶT MUA HÀNG SỐ PO-5
Nhà cung cấp | Mã số thuế | Hiệu lực
Supplier | 0012345678 | ÁP DỤNG
Supplier | 0099999999 | ĐÃ HỦY
SKU | Tên hàng hóa | ĐVT | Số lượng đặt | Đơn giá (đồng) | Thành tiền (đồng) | Hiệu lực
VT-7 | Item | bộ | 3 | 1.000 | 3.000 | ÁP DỤNG
VT-7 | Item | bộ | 9 | 2.000 | 18.000 | ĐÃ HỦY
'''

def test_po_transcription_accepts_only_active_supplier_and_line():
    assert load_pos([PO])==[{'id':'PO-5','tax':'0012345678','total':3000,'lines':[{'sku':'VT-7','quantity':3,'price':1000}]}]
    with pytest.raises(ValueError):load_pos([PO.replace('3.000','3.001')])
    with pytest.raises(ValueError):load_pos([PO.replace('ĐÃ HỦY','ÁP DỤNG')])

def test_invoice_preserves_seller_tax_and_leading_invoice_zeros(tmp_path):
    p=tmp_path/'invoice.xml'
    p.write_text('<HDon><SoPO>PO-5</SoPO><NBan><MST>0012345678</MST></NBan><NMua><MST>0099999999</MST></NMua><KHHDon>ABC</KHHDon><SHDon>0000123</SHDon><TgTTTBSo>3000</TgTTTBSo><HHDVu><MHHDVu>VT-7</MHHDVu><SLuong>3</SLuong><DGia>1000</DGia></HHDVu></HDon>')
    bill=invoice(p)
    assert bill['tax']=='0012345678' and bill['number']=='0000123'
    entries=[{'mst_ban':bill['tax'],'ky_hieu':'ABC','so_hoa_don':'0000123','trang_thai':'DA_GHI_SO','ngay_hach_toan':'2026-01-01','ma_dong':'A','loai':'CHI','so_tien':'100'},
             {'mst_ban':bill['tax'],'ky_hieu':'ABC','so_hoa_don':'0000123','trang_thai':'DA_GHI_SO','ngay_hach_toan':'2026-01-01','ma_dong':'B','loai':'DAO','so_tien':'100'}]
    result=decide(load_pos([PO])[0],bill,{'VT-7':3},entries,3000,'2026-01-01')
    assert result=={'status':'Đã duyệt','reason_code':None,'con_lai':3000,'but_toan':['A','B']}
