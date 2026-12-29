<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useRouter} from 'vue-router'
import PagePager from './PagePager.vue'
import FormPanel,{type Field} from './FormPanel.vue'
import DataTable from './DataTable.vue'
import RentalApplication from './RentalApplication.vue'
import {endpoint,useSession} from './api'
const session=useSession()
const props=defineProps<{page:string,data:any}>()
const router=useRouter(),contactQuery=ref('')
watch(()=>props.data.query,v=>contactQuery.value=v||'',{immediate:true})
function searchContacts(page=1){router.push({path:'/rental-contacts',query:{q:contactQuery.value||undefined,page}})}
const intakeLabels:Record<string,string>={source_eligible:'来源标记：可用',needs_scope_validation:'来源标记：待核验（仅供参考）',excluded_by_source:'来源标记：排除（仅供参考，不等于停止联系）'}
const brokerFieldLabels:Record<string,string>={broker_id:'来源编号',full_name:'姓名',company_name:'公司',job_title:'职位',office_name:'办公机构',office_address:'经纪人办公地址（非出租房源）',city:'城市',state:'州',postal_code:'邮编',country:'国家',scope_status:'来源范围标记',business_email:'业务邮箱',mobile_phone:'手机',office_phone:'办公室电话',direct_phone:'直线电话',unknown_phone:'其他电话',license_numbers:'执照号',profile_urls:'个人资料链接',source_codes:'数据来源',biography_excerpt:'简介',last_seen_at:'数据采集时间'}
const emit=defineEmits<{submit:[path:string,data:FormData];action:[path:string,values:Record<string,any>]}>()
const f=(name:string,label:string,type='text',value:any='',required=false):Field=>({name,label,type,value,required})
const hidden=(name:string,value:any):Field=>f(name,'','hidden',value)
const select=(name:string,label:string,options:any[],value:any=''):Field=>({name,label,options,value})
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const accounts=computed(()=>(props.data.accounts||[]).map((a:any)=>({value:a.id,label:a.email_address})))
const scopeOptions=[{value:'contact',label:'整个联系人（含已关联助理）'},{value:'conversation',label:'指定邮件会话'},{value:'office',label:'指定办公室'}]
const taskActions=[{value:'done',label:'完成 / 已处理'},{value:'cancelled',label:'取消（尚未提交的跟进将被拦截）'},{value:'reschedule',label:'明确期限 / 重新排期'},{value:'accepted_for_application',label:'报价：同意交申请审核'},{value:'negotiate',label:'报价：需要继续协商'},{value:'declined',label:'报价：不接受'}]
const materialTypes=[['unclassified','待分类'],['interior_video','室内实况视频'],['exterior_video','室外实况视频'],['company_sign_outdoor','室外公司名视频'],['water_bill','水账单'],['electricity_bill','电账单'],['garbage_bill','垃圾账单'],['internet_bill','网费账单']].map(([value,label])=>({value,label}))
const taskKind:Record<string,string>={human_reply:'人工接手后新来信',contact_review:'联系对象 / 渠道人工核对',opening:'首次询价',no_reply:'无回复跟进',promise:'对方承诺',condition:'前置条件',handoff:'人工申请认领',fee_decision:'费用决定',return_question:'人工退回补问'}
const statusLabels:Record<string,string>={open:'待处理',blocked:'待明确 / 受阻',queued:'已排队',sent:'已提交发信',done:'已处理',cancelled:'已取消',superseded:'已被新来信替代',exhausted:'已达跟进上限',uncertain:'投递待核对'}
const feeStages:Record<string,string>={awaiting_our_decision:'待我方决定',accepted_for_application:'同意交申请审核（非付款授权）',negotiate:'要求继续议价',declined:'我方不接受'}
const tasks=computed(()=>(props.data.tasks||[]).map((t:any)=>({...t,kind_label:taskKind[t.kind]||t.kind,status_label:statusLabels[t.status]||t.status,decision_label:t.kind==='fee_decision'?(feeStages[t.payload?.stage]||'待决定'):'—'})))
const sample='Suite B is an independent commercial office, available now. Rent is USD 4800 per month.'
const rawSample=JSON.stringify({intent:'business',updates:[{field:'monthly_rent',value:{amount:4800,currency:'USD',period:'month'},source_id:'current',evidence:'Rent is USD 4800 per month.',correction:false}],questions:[],office_reference:{reference:'Suite B',source_id:'current',evidence:sample}},null,2)
const labFields=computed<Field[]>(()=>[hidden('session_id',props.data.result?.session_id||''),select('mode','解析方式',[{value:'offline',label:'结构化离线回放（不调用模型）'},{value:'model',label:'已配置真实模型解析（仍不发信）'}],'offline'),f('content','本轮对方邮件','textarea',sample,true),f('extraction','离线结构化识别结果 JSON（真实模型模式忽略）','textarea',rawSample)])
</script>
<template>
 <template v-if="page==='rental_contacts'">
  <section class="panel"><h2>联系人目录 · {{data.total??0}} 个邮箱</h2><form style="display:flex;gap:12px;max-width:700px" @submit.prevent="searchContacts()"><el-input v-model="contactQuery" placeholder="搜索邮箱、姓名、公司、城市、电话或执照号" clearable aria-label="查找联系人"/><el-button native-type="submit" type="primary">查询</el-button></form></section>
  <el-alert title="先登记房东或经纪人邮箱即可，不要求先有地址。明确时区后，系统使用固定发件邮箱联系。" type="info" :closable="false"/>
  <FormPanel title="新增 / 更新联系人" :fields="[f('email','联系邮箱','email','',true),f('label','姓名 / 备注'),f('timezone','联系时区（留空按默认发送时区安排）','text','',!session.autonomous),select('account_id','固定发件邮箱',[{value:'',label:'自动分配一个固定邮箱'},...accounts])]" @submit="emit('submit','/rental-contacts/save',$event)"/>
  <details v-for="c in data.contacts||[]" :key="c.email" class="panel"><summary>{{c.label||c.email}} · {{c.email}} · {{c.timezone||'时区待配置'}} <b v-if="c.suppressed">已停止联系</b> <el-tag v-if="!c.active" type="info">未启用外联</el-tag></summary><p>{{intakeLabels[c.intake_state]||''}}</p><p>关联邮箱：{{c.aliases?.join('、')||'无'}} · 固定发件账号 {{c.owner_account_id||'待分配'}}</p>
   <details v-for="(source,i) in c.source_rows||[]" :key="i"><summary>{{source.source_file||'来源'}} · {{source.source_sheet}} 第 {{source.source_row}} 行 · {{source.data?.company_name}}</summary><dl class="broker-fields"><template v-for="(value,key) in source.data" :key="key"><dt>{{brokerFieldLabels[String(key)]||key}}</dt><dd>{{value||'—'}}</dd></template></dl></details>
   <FormPanel :fields="[hidden('email',c.email),f('label','姓名 / 备注','text',c.label),f('timezone','联系人时区','text',c.timezone),select('account_id','固定发件邮箱',[{value:'',label:'保留现有分配'},...accounts],c.owner_account_id||'')]" @submit="emit('submit','/rental-contacts/save',$event)"/>
  </details>
  <PagePager :page="data.page||1" :total="data.total||0" @change="searchContacts"/>
  <h2>参与人身份与接续记录</h2><p>系统自动向原联系人确认新参与人，确认后自动处理保留的原信。关联仅在对应发件账号和会话内生效；已明确抄送的参与人可自动关联。</p>
  <article v-for="c in data.candidates||[]" :key="c.id" class="panel"><p><b>{{c.sender}}</b> → {{c.canonical}} · {{c.status}}</p><p>{{c.subject}}</p><pre>{{c.preview}}</pre><p>{{c.note}}</p><template v-if="c.status==='pending'&&!session.autonomous"><el-button @click="emit('action',`/rental-contacts/candidates/${c.id}/approve`,{})">确认关联并交后台处理</el-button><el-button @click="emit('action',`/rental-contacts/candidates/${c.id}/reject`,{})">忽略此参与人</el-button></template></article>
  <details class="panel"><summary>联系开关与停止记录（可选管理操作）</summary><FormPanel title="停止 / 恢复联系" :fields="[...(session.autonomous?[hidden('scope','contact'),select('target','联系人',(data.contacts||[]).map((c:any)=>({value:c.email,label:c.label?c.label+' · '+c.email:c.email})))]:[select('scope','生效范围',scopeOptions,'contact'),f('target','目标（联系邮箱 / 会话 key / 办公室 key）','text','',true)]),select('action','操作',[{value:'stop',label:'停止联系'},{value:'resume',label:'解除停止；保留显式暂停状态'}],'stop'),f('reason','处理依据','textarea','',true)]" @submit="emit('submit','/rental-contacts/suppression',$event)"/>
  <DataTable :rows="data.suppressions||[]" :columns="cols('scope:范围,target:目标,reason:依据,created_at:记录时间')"/>
  </details>
 </template>
 <template v-if="page==='rental_work'">
  <div class="stats"><article v-for="(label,key) in {contacts:'已沟通联系人',offices:'办公室记录',submitted:'已提交申请',leased:'人工确认成交',lost:'未成交'}" :key="key"><strong>{{data.counts?.[key]||0}}</strong><span>{{label}}</span></article></div>
  <div class="panel"><p>自动无回复跟进：{{data.followup_enabled?'开启':'暂停'}}。默认等待48小时、每个会话最多2封；承诺期限内不提前催问，停止联系和人工接手后拦截待发跟进。</p><el-button @click="emit('action','/rental-work/followup',{enabled:data.followup_enabled?'0':'1'})">{{data.followup_enabled?'暂停':'开启'}}无回复自动跟进</el-button> <a :href="endpoint('/rental-work/export')">导出租赁交接 CSV（含依据、费用、待办和材料）</a></div>
  <h2>跟进待办</h2><DataTable :rows="tasks" :columns="cols('id:ID,recipient:联系人,case_id:办公室案件,kind_label:事项,status_label:状态,decision_label:费用决定,due_at:期限（UTC）,owner:负责人,note:说明')"/>
  <details class="panel"><summary>已确认的沟通偏好（未知请留空）</summary><p>仅由我方填写，房东邮件不会自动修改。可看房时间不代表已预约，公司资料仍由人工后续提供。</p><FormPanel :key="JSON.stringify(data.preferences||{})" title="地区、面积与可看房时间" :fields="[f('search_area','我方确认的找房地区','text',data.preferences?.search_area||''),f('office_size','我方确认的面积要求（含单位）','text',data.preferences?.office_size||''),f('viewing_availability','我方可看房时间（请写时区）','text',data.preferences?.viewing_availability||'')]" @submit="emit('submit','/rental-work/preferences',$event)"/></details>
  <el-alert v-if="tasks.some((t:any)=>t.overdue)" title="有待办已逾期，请负责人处理；逾期不会自动记为已完成。" type="warning" :closable="false"/>
  <FormPanel title="处理待办 / 明确承诺时间 / 决定报价" :fields="[select('id','待办',tasks.map((t:any)=>({value:t.id,label:'#'+t.id+' '+t.kind_label+' '+t.recipient}))),select('action','处理方式',taskActions,'done'),f('owner','处理人','text','',true),f('due_at','重新排期的 UTC 时间 YYYY-MM-DD HH:MM:SS'),f('note','处理记录 / 报价决定依据','textarea','',true)]" @submit="emit('submit','/rental-work/tasks/'+$event.get('id'),$event)"/>
  <h2>材料接收与核验</h2><p>收到文件只记为待核验。室外实况与公司名可以来自同一视频；每项内容分别核验，不要求重复拍摄。</p>
  <DataTable :rows="data.materials||[]" :columns="cols('id:ID,case_id:案件,material_type:内容,status:状态,filename:文件,verified_by:核验人,note:核验记录')"><template #actions="{row}"><a v-if="row.attachment_id" :href="endpoint(`/rental-work/materials/${row.id}/download`)">下载原文件</a></template></DataTable>
  <FormPanel title="关联已收附件（同一视频可分别关联室外实况与公司名两项）" :fields="[select('case_id','办公室案件',(data.cases||[]).map((c:any)=>({value:c.id,label:'#'+c.id+' '+(c.office_reference||c.property_id)}))),select('attachment_id','已收邮件附件',(data.attachments||[]).map((a:any)=>({value:a.id,label:'#'+a.id+' '+a.filename+' '+a.sender}))),select('material_type','材料内容',materialTypes,'unclassified'),hidden('status','received_unverified'),f('owner','处理人','text','',true),f('note','归属依据','textarea','',true)]" @submit="emit('submit','/rental-work/materials',$event)"/>
  <FormPanel title="核验已关联材料" :fields="[select('id','材料',(data.materials||[]).map((m:any)=>({value:m.id,label:'#'+m.id+' '+m.filename}))),select('material_type','材料内容',materialTypes,'unclassified'),select('status','状态',[{value:'received_unverified',label:'已收到，待核验'},{value:'verified',label:'人工核验通过'},{value:'rejected',label:'核验不通过'},{value:'promised',label:'仅承诺，尚未收到'}],'received_unverified'),f('owner','核验人','text','',true),f('note','核验依据','textarea','',true)]" @submit="emit('submit','/rental-work/materials',$event)"/>
  <h2>办公室进展与结果</h2><details v-for="c in data.cases||[]" :key="c.id" class="panel"><summary>#{{c.id}} {{c.office_reference||c.property_id}} · {{c.recipient}} · {{c.outcome||c.status}} <b v-if="c.needs_attention">收到新邮件，请负责人查看</b></summary><p>办公室 key：{{c.conversation_key}}<br>会话 key：{{c.root_key||c.conversation_key}}</p><RentalApplication :cases="[c]"/><p v-if="c.outcome_note">结果记录：{{c.outcome_note}}</p><FormPanel title="记录申请结果 / 退回指定事项补问" :fields="[select('action','操作',[{value:'submitted',label:'已实际提交申请'},{value:'leased',label:'已实际租到房子'},{value:'lost',label:'未成交'},{value:'return_questions',label:'退回 Agent 补问指定事项'}],'submitted'),f('owner','负责人','text',c.assigned_to||'',true),{name:'fields',label:'需补问的事项',multiple:true,options:data.fields||[],value:[]},f('note','结果依据 / 补问说明','textarea','',true)]" @submit="emit('submit','/rental-work/cases/'+c.id,$event)"/></details>
  <details class="panel"><summary>最近操作记录</summary><DataTable :rows="data.events||[]" :columns="cols('created_at:时间,case_id:案件,kind:事件,actor:处理人,payload_json:记录')"/></details>
 </template>
 <template v-if="page==='rental_lab'">
  <el-alert title="这里复用正式回复决策流程，不创建发信任务。离线模式检验结构化结果与策略；真实模型模式才检验模型识别，仍不会发邮件。" type="info" :closable="false"/>
  <DataTable :rows="data.readiness||[]" :columns="cols('name:运行检查,status:状态,detail:说明')"/>
  <FormPanel :key="data.result?.session_id||'new'" title="对话回放" :fields="labFields" submit="处理这一轮（不发信）" @submit="emit('submit','/rental-lab',$event)"/>
  <template v-if="data.result"><p>{{data.result.mode}} · 会话 {{data.result.session_id}}</p><a href="/rental-lab">新建测试会话</a><h2>拟回复邮件</h2><pre class="panel">{{data.result.reply||'本轮不回复'}}</pre><h2>对话记录</h2><article v-for="(entry,i) in data.result.history" :key="i" class="panel"><b>{{entry.speaker==='customer'?'对方来信':'Agent 拟回复'}}</b><pre>{{entry.text}}</pre></article><details class="panel"><summary>各办公室事实、依据和决策</summary><pre>{{JSON.stringify({decision:data.result.decision,offices:data.result.offices,metadata:data.result.metadata},null,2)}}</pre></details></template>
 </template>
</template>
<style scoped>pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:600px;overflow:auto;line-height:1.7}summary{cursor:pointer;line-height:1.8}h2{margin-top:28px}b{color:#b45309}</style>
