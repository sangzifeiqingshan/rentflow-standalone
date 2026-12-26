"""Clearly synthetic scenarios for human-reviewed, local-only trial runs."""


def fields(values):
    body='\n'.join(quote for _,_,quote in values)
    return body,{'intent':'business','questions':[],'updates':[{'field':f,'value':v,'evidence':q,'source_id':'current','correction':False} for f,v,q in values]}


def scenario(name):
    if name=='no_options':
        text='We do not have any offices available right now. Please check back later.'
        return text,{'intent':'business','updates':[],'questions':[],'conversation_intent':'no_options'}
    if name=='alternate_office':
        text='Suite B is available. The monthly rent for Suite B is USD 4500 per month.'
        return text,{'intent':'business','updates':[], 'questions':[],
            'office_reference':{'reference':'Suite B','source_id':'current','evidence':text},
            'offices':[{'reference':'Suite B','source_id':'current','evidence':text,'extraction':{'intent':'business','questions':[],
                'updates':[{'field':'monthly_rent','value':{'amount':4500,'currency':'USD','period':'month'},'source_id':'current','evidence':text,'correction':False}]}}]}
    if name=='questions':
        body='Which city and what size are you looking for? Can you visit tomorrow?'
        return body,{'intent':'business','updates':[],'questions':[body]}
    if name=='qualification':return fields([
        ('rental_available',True,'This office is available now.'),('commercial_address',True,'This is a commercial premises.'),
        ('shared_office',False,'This is not a shared or coworking office.'),('independent_office',True,'It provides a separate independent office environment.'),
        ('independent_water_bill',True,'Full separate water bills can be provided for this premises.'),
        ('independent_electricity_bill',True,'Full separate electricity bills can be provided for this premises.'),
        ('monthly_rent',{'amount':4800,'currency':'USD','period':'month'},'The all-in total rent is USD 4800 per month including all mandatory charges.')])
    if name=='services':return fields([
        ('deposit_one_pay_one',True,'A one-month deposit with monthly rent is acceptable.'),('rent_payment_methods','bank transfer','We accept bank transfer.'),
        ('garbage_bill',True,'Garbage bills can be issued.'),('internet_bill',True,'Internet bills can be issued.'),
        ('walkthrough_video',True,'We can record an indoor video of the actual room.'),('exterior_video',True,'We can record an outdoor video of the exterior.'),
        ('door_sign_video',True,'We can print your company name as a sign outside at the entrance and record an outdoor video.'),
        ('mail_receiving',True,'We can receive company letters.'),('mail_photo',True,'We can photograph received letters and send the photos.'),
        ('sublease_allowed',True,'A permitted sublease is available.')])
    if name in {'fees','fees_accepted'}:
        amount=150 if name=='fees' else 80
        video=('Our revised offer: ' if name=='fees_accepted' else '')+f'All indoor, outdoor and outdoor company-name filming costs USD {amount} one time.'
        mail='Receiving letters and sending photos costs USD 20 per month.'
        body,raw=fields([('video_fee',{'items':[{'scope':'all','amount':amount,'currency':'USD','unit':'one time','quote':video}]},video),
                       ('mail_fee',{'items':[{'scope':'both','amount':20,'currency':'USD','unit':'per month','quote':mail}]},mail)])
        if name=='fees_accepted':raw['updates'][0]['correction']=True
        return body,raw
    text={'phone':'Please call me to discuss the office.','stop':'Please do not contact us again.',
          'conditional':'Full separate water bills are available only after application approval.'}.get(name)
    if text:return text,{'intent':'business','updates':[],'questions':[]}
    raise ValueError('请选择有效的本地合成场景')


SCENARIOS=[{'value':name,'label':label} for name,label in [
    ('questions','询问我方地区、面积、看房时间'),('qualification','补充商业、独立办公、水电与月租条件'),
    ('services','补充视频、收信与租赁形式'),('fees','提供视频及收信报价（未自动同意）'),
    ('fees_accepted','同意协商后的视频80美元、收信拍照20美元/月'),
    ('conditional','要求先申请才能提供账单'),('no_options','暂时无办公室，继续争取后续推荐'),('alternate_office','经纪人改推另一间办公室（不继承旧条件）'),('phone','请求电话转人工'),('stop','要求停止联系')]]
