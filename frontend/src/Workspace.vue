<script setup lang="ts">
import {ref,computed,watch,onBeforeUnmount} from 'vue'
import {useRoute,useRouter} from 'vue-router'
import {readPage,postForm,endpoint,useSession} from './api'
import FormPanel,{type Field} from './FormPanel.vue'
import DataTable from './DataTable.vue'
import OriginalMail from './OriginalMail.vue'
import RentalProgress from './RentalProgress.vue'
import RentalApplication from './RentalApplication.vue'
import RentalOperations from './RentalOperations.vue'
import LandlordKnowledge from './LandlordKnowledge.vue'
import RentalTrial from './RentalTrial.vue'
import AccountDraft from './AccountDraft.vue'
import LocalSimulation from './LocalSimulation.vue'
import AutonomousOperations from './AutonomousOperations.vue'
import WorkspaceTabs from './WorkspaceTabs.vue'
import PagePager from './PagePager.vue'
import OverviewDetail from './OverviewDetail.vue'
import OperationLogs from './OperationLogs.vue'
import CompanyKnowledge from './CompanyKnowledge.vue'
import ReplyDetail from './ReplyDetail.vue'
import CallRequests from './CallRequests.vue'
import {Refresh,Download,ArrowLeft,View,Search,ChatLineSquare,CircleCheck,Timer} from '@element-plus/icons-vue'
const route=useRoute(),router=useRouter(),session=useSession()
const page=ref(''),d=ref<Record<string,any>>({}),error=ref(''),messages=ref<any[]>([]),busy=ref(false),loading=ref(false)
const summary=ref<any>(null),exportState=ref<any>(null)
let controller:AbortController|undefined
let loadVersion=0
async function accept(payload:any){
 if(payload.redirect){await router.replace(payload.redirect);await load();return}
 page.value=payload.page||page.value;d.value=payload.data||{};session.csrf=payload.csrf_token||session.csrf
 session.authenticated=!!payload.authenticated;session.demo=!!payload.demo;messages.value=payload.messages||[]
 session.operatingMode=payload.operating_mode||'live';session.autonomous=payload.automation_enabled!==false
}
async function load(){
 const version=++loadVersion,path=route.fullPath
 controller?.abort();const current=controller=new AbortController();error.value='';loading.value=true
 try{const payload=await readPage(path,current.signal);if(version===loadVersion&&!current.signal.aborted&&path===route.fullPath)await accept(payload)}catch(e:any){if(version===loadVersion&&e.name!=='AbortError')error.value=e.message}finally{if(version===loadVersion)loading.value=false}
}
async function submit(path:string,data:FormData){
 if(busy.value)return;controller?.abort();loadVersion++;loading.value=false;busy.value=true;error.value='';data.set('csrf_token',session.csrf)
 try{const payload=await postForm(path,data);if(payload.page)await accept(payload);else if(payload.redirect){await router.push(payload.redirect);await load()}else await load()}
 catch(e:any){error.value=e.message}finally{busy.value=false}
}
function action(path:string,values:Record<string,any>={},confirm=''){
 if(confirm&&!window.confirm(confirm))return
 const f=new FormData();for(const [k,v] of Object.entries(values))f.append(k,String(v));return submit(path,f)
}
const field=(name:string,label:string,type='text',value:any='',required=false):Field=>({name,label,type,value,required})
const hidden=(name:string,value:any):Field=>field(name,'','hidden',value)
const select=(name:string,label:string,options:NonNullable<Field['options']>,value:any=''):Field=>({name,label,options,value})
const accountOptions=computed(()=>(d.value.accounts||[]).map((a:any)=>({value:a.id,label:`${a.label||''} ${a.email_address}`})))
const accountFields=computed<Field[]>(()=>[
 field('label','备注','text','',true),field('display_name','发件人名称'),field('email_address','邮箱地址','email','',true),field('username','SMTP用户名','text','',true),field('smtp_host','SMTP服务器','text','',true),field('smtp_port','SMTP端口','number',587,true),
 {name:'security',label:'SMTP加密',value:'starttls',options:[{value:'starttls',label:'STARTTLS'},{value:'ssl',label:'SSL/TLS'}]},
 field('imap_host','IMAP服务器','text','',true),field('imap_port','IMAP端口','number',993,true),
 {name:'imap_security',label:'IMAP加密',value:'ssl',options:[{value:'ssl',label:'SSL/TLS'},{value:'starttls',label:'STARTTLS'}]},field('password',d.value.editing?'新密码（留空不修改）':'密码','password','',!d.value.editing)])
const sendFields=computed<Field[]>(()=>{
 const emails=(d.value.all_emails||[]).map((e:string)=>({value:e,label:e}))
 return [{name:'account_id',label:'发件邮箱',value:0,options:[{value:0,label:'自动分配，每个联系人固定一个邮箱'},...accountOptions.value]},hidden('campaign_token',d.value.campaign_token),{name:'start_email',label:'起始邮箱',value:d.value.start_email,options:emails},{name:'end_email',label:'结束邮箱',value:d.value.end_email,options:emails},{name:'selected_emails',label:'实际收件邮箱（按 Ctrl/Command 多选）',multiple:true,value:d.value.selected_emails,options:emails,required:true}]
})
function qaFields(row:any={}):Field[]{return [hidden('action','save'),hidden('id',row.id||''),field('title','标题','text',row.title||'',true),field('question','问题与中英文关键词','textarea',row.question||''),field('answer','参考答案','textarea',row.answer||'',true),field('category','分类','text',row.category||''),field('enabled','启用','checkbox',row.enabled===undefined?true:!!row.enabled)]}
const cols=(names:string)=>names.split(',').map(x=>{const [key,label]=x.split(':');return{key,label}})
const factDialog=ref(false),factCategory=ref<'questions'|'materials'|'information'>('questions')
const factSections=[{key:'questions',label:'问题'},{key:'materials',label:'所需资料'},{key:'information',label:'可用信息'}] as const
const factTitle=computed(()=>factSections.find(s=>s.key===factCategory.value)?.label||'')
function openFacts(key:typeof factCategory.value){factCategory.value=key;factDialog.value=true}
const title=computed(()=>page.value==='overview_detail'?(d.value.label||'概览明细'):({dashboard:'概览',reply_detail:'邮件详情与联系人进度',call_requests:'电话跟进',company_knowledge:'公司资料库',operation_logs:'运行日志',login:'登录',setup:'初始化管理员',accounts:'发件邮箱',account_form:'邮箱配置',account_import:'批量导入邮箱',account_draft:'待配置邮箱',quick_send:'批量联系',jobs:'投递记录',auto_reply_logs:'投递记录',knowledge:'房源资料',reply_knowledge:'内部参考',backups:'运行与备份',inbox:'邮件原文',follow_up:'收件箱',follow_up_detail:'联系人进度与往来',reply_history:'邮件往来详情',landlord_knowledge:d.value.is_test?'测试中心':'联系人与档案',rental_contacts:'联系人与档案',rental_work:'自动租赁工作台',rental_trial:'测试中心',rental_ops:'运行与备份',rental_simulation:'测试中心',rental_lab:'测试中心',rental_applications:'自动租赁工作台'}[page.value]||'MailPilot'))
const informationLabel=(r:any)=>r.information_state==='yes'?'已获得':r.information_state==='unknown'?'待核对':'未获得'
const replyPath=(r:any)=>`/inbox/follow-up/${r.account_id}/${encodeURIComponent(r.peer)}`
const replyTable=computed(()=>(d.value.contacts||[]).map((r:any)=>({...r,_key:replyPath(r),questions_count:(r.questions||[]).length,materials_count:(r.materials||[]).length,information_label:informationLabel(r)})))
const description=computed(()=>page.value==='overview_detail'?'按真实业务数据查询，保留每条记录的状态和出处。':({reply_detail:'定位当前邮件原文、附件、房源链接和同一联系人往来。',call_requests:'集中保存电话请求，分配给业务员后记录沟通情况。',company_knowledge:'按公司保存资料和原件，按邮箱对应关系用于后续沟通。',rental_simulation:'用虚拟房东检查连续邮件往来、故障恢复及自动申请推进。',landlord_knowledge:'按房东查询回复原文、办公室条件及出处；历史测试邮件使用隔离存储。',rental_contacts:'登记经纪人、固定发件身份和关联参与人。',rental_work:'按预设边界自动跟进、议价、处理材料并推进申请。',rental_trial:'逐轮人工审核拟回复，记录模拟申请和结果；不发真实邮件。',rental_ops:'检查本地数据库、队列、心跳与备份，恢复副本先暂停自动任务。',rental_lab:'不发邮件，逐轮验证办公室条件和回复决策。',rental_applications:'按预设条件自动议价、准备申请并跟踪真实回执。',dashboard:'集中查看邮件任务、业务状态与自动化运行情况。',quick_send:'创建发送任务，统一管理发件邮箱和收件范围。',jobs:'追踪每封邮件的投递进度与处理结果。',auto_reply_logs:'查看自动回复进度，管理会话与失败重试。',follow_up:'集中整理客户回信，查看问题、所需资料和可用信息。',follow_up_detail:'汇总同一客户的多封回信，保留每条信息的原文依据。',knowledge:'维护房源资料和客户邮箱索引。',reply_knowledge:'管理 AI 回复时使用的内部参考资料。',accounts:'管理发件账号、连接配置与绑定记录。',backups:'查看和下载已有的数据备份。',inbox:'查看客户邮件原文、附件与关联的我方发信。'}[page.value]||'管理邮件业务，保持工作有序。'))
const pages=computed(()=>d.value.pages||d.value.page_count||(page.value==='reply_knowledge'?Math.max(1,Math.ceil((d.value.total||0)/50)):1))
const paginatedPages=['jobs','auto_reply_logs','follow_up','knowledge','reply_knowledge','accounts']
const pageTotal=computed(()=>Number(d.value.total??d.value.record_count??d.value.result_count??0))
function goPage(n:number){router.push({path:route.path,query:{...route.query,page:n}})}
async function extract(retry=false){
 if(busy.value)return;busy.value=true;error.value=''
 try{const f=new FormData();f.set('csrf_token',session.csrf);f.set('validity',String(d.value.validity));if(retry)f.set('retry','1');summary.value=await postForm(`/inbox/${d.value.account_id}/messages/${d.value.detail.uid}/summary`,f)}catch(e:any){error.value=e.message}finally{busy.value=false}
}
async function exportProgress(){if(!d.value.latest_export)return;try{exportState.value=await readPage(`/inbox/exports/${d.value.latest_export.id}`)}catch(e:any){error.value=e.message}}
watch(()=>route.fullPath,()=>{factDialog.value=false;summary.value=null;exportState.value=null;load()},{immediate:true})
const timer=window.setInterval(()=>{
 if(document.hidden||busy.value||loading.value||document.activeElement?.matches('input,textarea,select'))return
 if(['reply_detail','dashboard','jobs','auto_reply_logs','follow_up','follow_up_detail','rental_applications','rental_ops',...(route.query.view==='settings'?[]:['rental_work'])].includes(page.value))load()
 if(exportState.value&&exportState.value.status!=='done')exportProgress()
},10000)
onBeforeUnmount(()=>{clearInterval(timer);controller?.abort()})
</script>
<template><header class="page-heading"><div><div class="page-eyebrow">MAILPILOT WORKSPACE</div><h1>{{title}}</h1><p class="page-description">{{description}}</p></div><el-button :icon="Refresh" @click="load" :loading="loading" :disabled="busy">刷新</el-button><el-button text v-if="session.authenticated" @click="action('/logout')">退出</el-button></header>
<el-alert v-if="error" :title="error" type="error" show-icon :closable="false"/><el-alert v-for="(m,i) in messages" :key="i" :title="m[1]" type="success" show-icon :closable="false"/><p v-if="busy" role="status">正在处理，请勿重复提交…</p>
<section class="page-content" :class="['page-'+page,{pending:busy}]">
<WorkspaceTabs/>
<FormPanel v-if="page==='login'||page==='setup'" :key="page" :fields="page==='login'?[field('password','管理员密码','password','',true)]:[field('password','管理员密码（至少8位）','password','',true),field('confirm','确认密码','password','',true)]" :submit="page==='login'?'登录':'初始化'" @submit="submit(route.path,$event)"/>
<template v-if="page==='dashboard'">
 <div class="overview-grid"><RouterLink v-for="card in d.overview_cards||[]" :key="card.key" :to="card.href" class="overview-card" :class="'overview-'+card.key"><span class="overview-card-heading">{{card.label}}<span aria-hidden="true">↗</span></span><strong>{{Number(card.count||0).toLocaleString()}}</strong><small>{{card.description}}</small><span class="overview-card-link">查看详情 →</span></RouterLink></div>
 <div v-if="d.daily_outreach?.enabled" class="panel"><h2>今日首询（加州 {{d.daily_outreach.local_day}}）</h2><p>已提交服务器 {{d.daily_outreach.sent}} / {{d.daily_outreach.total_limit}} 封 · 在途预留 {{d.daily_outreach.reserved}} · 待确认 {{d.daily_outreach.uncertain}}</p><p>同一收件邮箱每天最多一封；每个发件账号每天最多 {{d.daily_outreach.per_account_limit}} 封主动联系，正常自动回复另计。<RouterLink to="/operation-logs">查看发送与暂停日志 →</RouterLink></p></div>
 <div v-if="d.launch_campaign" class="panel"><h2>交叉发送任务总额度 · {{d.launch_campaign.max_openings}} 封</h2><p>计划起始日 {{d.launch_campaign.local_date}} · 此处为跨日累计任务额度，不是今日发送量</p><p>本轮总额 {{d.launch_campaign.reserved}} / {{d.launch_campaign.max_openings}} · 实际待发 {{d.launch_campaign.queued}} · 发送成功 {{d.launch_campaign.sent}} · 失败 {{d.launch_campaign.failed}} · 投递待核对 {{d.launch_campaign.unknown}}</p><p>状态：{{({scheduled:'等待加州工作时段',running:'执行中',paused:'异常自动暂停',expired:'本轮工作日已结束'} as Record<string,string>)[d.launch_campaign.status]||d.launch_campaign.status}}</p><p v-if="d.launch_campaign.pause_reason" class="error">{{d.launch_campaign.pause_reason}}</p><small>重试沿用原额度；后续自动回复单独统计。工作时段内执行，正常协商回复另计。</small></div>
 <div class="panel"><p>定时发送：{{d.scheduled_enabled?'开启':'暂停'}} · 自动回复：{{d.auto_reply_enabled?'开启':'暂停'}}</p><p>固定发送时间：美国加州周一至周五08:00–18:00，自动处理夏令时。每个收件邮箱每个加州自然日最多一封主动首询，后续日期继续交叉发送，不再无回复催发；新来信在工作时段尽快回复，时段外等待下一个加州工作日08:00。</p>
 <el-button @click="action('/scheduled-inquiries/toggle',{enabled:d.scheduled_enabled?'0':'1'},'确认更改自动发送开关？开启后后台可能创建发送任务。')">{{d.scheduled_enabled?'暂停':'开启'}}定时发送</el-button>
 <el-button @click="action('/auto-reply/toggle',{enabled:d.auto_reply_enabled?'0':'1'},'确认更改自动回复开关？')">{{d.auto_reply_enabled?'暂停':'开启'}}自动回复</el-button>
</div>
 <DataTable :rows="d.jobs||[]" :columns="cols('id:ID,recipients:收件人,subject:主题,status:状态,scheduled_at:计划时间（UTC）')"/>
</template>
<OperationLogs v-if="page==='operation_logs'" :data="d"/>
<ReplyDetail v-if="page==='reply_detail'" :data="d" @action="action"/>
<CallRequests v-if="page==='call_requests'" :data="d" @submit="submit"/>
<CompanyKnowledge v-if="page==='company_knowledge'" :data="d"/>
<OverviewDetail v-if="page==='overview_detail'" :data="d"/>
<LandlordKnowledge v-if="page==='landlord_knowledge'" :data="d" @submit="submit" @action="action" @navigate="(path,query)=>router.push({path,query})"/>
<AutonomousOperations v-if="session.autonomous&&['rental_work','rental_applications'].includes(page)" :data="d" :page="page" @submit="submit"/>
<LocalSimulation v-if="page==='rental_simulation'" :data="d" @submit="submit"/>
<AccountDraft v-if="page==='account_draft'" :data="d" @submit="submit"/>
<RentalTrial v-if="['rental_trial','rental_ops'].includes(page)" :page="page" :data="d" @submit="submit"/>
<RentalOperations v-if="['rental_contacts','rental_lab',...(!session.autonomous?['rental_work']:[])].includes(page)" :page="page" :data="d" @submit="submit" @action="action"/>
<template v-if="page==='rental_applications'&&!session.autonomous">
 <el-alert title="条件符合的案件进入待申请；不支持服务或押付方案存在差异的案件先由人工判断。接手不代表已签约、付款或租房成功。" type="info" :closable="false" show-icon/>
 <el-empty v-if="!d.applications?.length" description="暂无待人工处理的租赁申请"/>
 <article v-for="c in d.applications||[]" :key="c.id" class="panel">
  <p><b>{{c.property_id}}</b> · {{c.recipient}} <RouterLink :to="'/inbox/follow-up/'+c.account_id+'/'+encodeURIComponent(c.recipient)">查看邮件往来</RouterLink></p>
  <RentalApplication :cases="[c]"/>
  <FormPanel :key="'claim-'+c.id" title="接手申请 / 更新负责人" :fields="[field('owner','负责人','text',c.assigned_to||'',true),field('note','申请备注','textarea',c.operator_note||'')]" submit="确认人工接手" @submit="submit('/rental-applications/'+c.id+'/claim',$event)"/>
 </article>
</template>
<template v-if="page==='accounts'"><div class="panel"><RouterLink to="/accounts/new">绑定邮箱</RouterLink> · <RouterLink to="/accounts/import">批量导入</RouterLink><p v-if="d.additions_locked">新增邮箱已锁定，已有邮箱正常使用。</p></div><DataTable :rows="d.accounts||[]" :columns="cols('id:ID,label:备注,email_address:邮箱,smtp_host:SMTP,imap_host:IMAP')"><template #actions="{row}"><RouterLink :to="`/accounts/${row.id}/edit`">编辑</RouterLink><el-button @click="action(`/accounts/${row.id}/test`)">测试连接</el-button><el-button type="danger" plain @click="action(`/accounts/${row.id}/delete`,{},'确认删除邮箱？')">删除</el-button></template></DataTable><PagePager :page="d.page||1" :total="d.total||0" label="发件邮箱分页" @change="goPage"/><h2>已保存待配置（不自动收发）</h2><p v-for="draft in d.drafts||[]" :key="draft.id"><RouterLink :to="'/accounts/drafts/'+draft.id">{{draft.email_address}}</RouterLink> · {{draft.config_issue||'配置已保存，待验证'}}</p><h2>绑定审计</h2><DataTable :rows="d.audit||[]" :columns="cols('created_at:时间,email_address:邮箱,source:来源,source_name:文件')"/><PagePager :page="d.audit_page||1" :total="d.audit_total||0" label="绑定审计分页" @change="router.push({path:route.path,query:{...route.query,audit_page:$event}})"/></template>
<FormPanel v-if="page==='account_form'" :key="route.fullPath" :fields="accountFields" :initial="d.values" @submit="submit(route.path,$event)"/>
<template v-if="page==='account_import'"><p>支持CSV、Excel，最多 {{d.max_accounts}} 个。默认先保存账号，SMTP/IMAP配置可稍后补齐；不会自动连接服务器或发信。</p><FormPanel :fields="[field('file','邮箱文件','file','',true),select('import_mode','导入方式',[{value:'save',label:'先保存，暂不连接服务器'},{value:'verify',label:'测试连接通过后直接绑定'}],'save')]" submit="导入邮箱" @submit="submit(route.path,$event)"/><DataTable :rows="d.results||[]" :columns="cols('line:行号,email_address:邮箱,status:结果,smtp:SMTP,imap:IMAP')"/></template>
<template v-if="page==='quick_send'"><p>正文和主题由租房链路生成；发送仍遵守限速、额度、去重与时区规则。每个收件人累计最多1封主动首询，自动回复不计入。</p><details class="panel"><summary>首封通用预览</summary><pre>{{d.rentflow_opening}}</pre></details><FormPanel :key="route.fullPath+'-'+d.campaign_token" :fields="sendFields" submit="加入发送队列" confirm="确认创建发送任务？后台任务运行时将实际投递。" @submit="submit(route.path,$event)"/></template>
<template v-if="page==='jobs'"><p>共 {{d.total}} 条，SMTP已接收排前；不保证已进入对方收件箱。</p><DataTable :rows="d.jobs||[]" :columns="cols('id:ID,subject:主题,recipients:收件人,account_label:发件邮箱,status:状态,attempts:次数,scheduled_at:计划时间（UTC）,error_message:说明')"><template #actions="{row}"><el-button v-if="row.status==='queued'" @click="action(`/jobs/${row.id}/cancel`)">取消</el-button><el-button v-if="['failed','cancelled'].includes(row.status)" @click="action(`/jobs/${row.id}/retry`,{},'确认重试此发送任务？')">重试</el-button><el-button type="danger" text @click="action(`/jobs/${row.id}/delete`,{},'确认删除记录？已发邮件无法撤回。')">删除</el-button></template></DataTable><p v-for="(v,k) in d.recipient_waits" :key="k">任务 {{k}}：{{v}}</p><p v-for="(v,k) in d.quota_waits" :key="k">任务 {{k}}：每日额度限制，预计 {{v}} 继续</p></template>
<template v-if="page==='auto_reply_logs'"><DataTable :rows="d.logs||[]" :columns="cols('sender:客户邮箱,receiving_account:我方邮箱,subject:主题,status:本封状态,thread_state:会话状态,thread_reply_count:轮数,error_message:说明')"><template #actions="{row}"><RouterLink :to="`/auto-reply/logs/${row.id}/history`">邮件往来</RouterLink><details><summary>查看我方回复</summary><pre>{{row.reply_body||'暂无回复正文'}}</pre><p>{{d.guard_notes?.[row.id]}}</p></details><el-button v-if="!['paused','handoff'].includes(row.thread_state)" @click="action(`/auto-reply/logs/${row.id}/state`,{state:'paused'})">暂停</el-button><el-button v-else @click="action(`/auto-reply/logs/${row.id}/state`,{state:'waiting_customer'})">恢复</el-button><el-button v-if="row.status==='failed'&&!row.outbound_id&&!row.replied_at" @click="action(`/auto-reply/logs/${row.id}/retry`,{page:d.page})">再次重试</el-button><el-button type="danger" text @click="action(`/auto-reply/logs/${row.id}/delete`,{grouped:1},'确认移除汇总显示？底层去重记录保留。')">删除</el-button></template></DataTable></template>
<template v-if="page==='reply_history'"><article v-for="row in d.rows" :key="row.id" class="panel"><h2>{{row.subject}}</h2><p>{{row.email_address}} · {{row.sender}} · {{row.received_at}} UTC</p><h3>客户来信</h3><pre>{{row.question}}</pre><h3>我方回复（{{row.outgoing_status}}）</h3><pre>{{row.outgoing_body||'暂无已保存正文'}}</pre><p>{{row.error_message}} {{d.guard_notes?.[row.id]}}</p></article></template>
<template v-if="page==='knowledge'"><p>{{d.record_count}} 条房源 · {{d.email_count}} 个邮箱索引</p><FormPanel :key="'knowledge-'+(d.preview_token||'new')" :fields="[{...field('workbook','知识库文件','file','',!d.preview_token),multiple:true},{name:'mode',label:'导入方式',value:'append',options:[{value:'append',label:'追加保留原数据'},{value:'replace',label:'覆盖替换原数据'}]},hidden('preview_token',d.preview_token||''),field('preview','只预览','checkbox',true)]" submit="提交导入" confirm="确认执行所选导入操作？覆盖模式将替换房源库。" @submit="submit(route.path,$event)"/><DataTable v-if="d.preview_records" :rows="d.preview_records.slice(0,50)" :columns="cols('address:地址,emails:邮箱,price:价格')"/><DataTable :rows="d.records||[]" :columns="cols('id:ID,address:地址,emails:邮箱,price:价格,area:面积,agent_name:中介')"><template #actions="{row}"><el-button type="danger" text @click="action(`/knowledge/${row.id}/delete`,{},'确认删除房源？')">删除</el-button></template></DataTable></template>
<template v-if="page==='reply_knowledge'"><FormPanel title="新增内部参考" :fields="qaFields()" @submit="submit(route.path,$event)"/><FormPanel title="导入问答" :fields="[hidden('action','import'),field('file','文件','file','',true)]" @submit="submit(route.path,$event)"/><details v-for="row in d.rows" :key="row.id" class="panel"><summary>{{row.title}}</summary><FormPanel :fields="qaFields(row)" @submit="submit(route.path,$event)"/><el-button type="danger" plain @click="action(route.path,{action:'delete',id:row.id},'确认删除问答？')">删除</el-button></details></template>
<template v-if="page==='backups'"><DataTable :rows="d.backups||[]" :columns="cols('name:文件名,size:字节,created_at:时间,record_count:记录数')"><template #actions="{row}"><a :href="endpoint(`/backups/${encodeURIComponent(row.name)}/download`)">下载</a><el-button @click="action(`/backups/${encodeURIComponent(row.name)}/delete`,{},'确认删除备份？')">删除</el-button></template></DataTable></template>

<template v-if="page==='inbox'"><div class="back-link"><RouterLink to="/inbox/follow-up"><el-icon><ArrowLeft/></el-icon>返回收件箱</RouterLink></div><p class="error">{{d.load_error||d.detail_error}}</p><article v-if="d.detail" class="panel"><h2>{{d.detail.subject}}</h2><p>{{d.detail.sender}}</p><pre>{{d.detail.body}}</pre><a v-for="(a,i) in d.detail.attachments" :key="i" :href="endpoint(`/inbox/${d.account_id}/messages/${d.detail.uid}/attachments/${a.index??i}?validity=${d.validity}`)">{{a.filename||a.name||'附件'}}</a><h3>对应我方发信</h3><pre v-if="d.linked_mail?.parent">{{d.linked_mail.parent.body}}</pre><p v-else>未找到可确认关联的原邮件</p><details v-for="(r,i) in d.linked_mail?.responses" :key="i"><summary>我方后续回复 · {{r.sent_at}}</summary><pre>{{r.body}}</pre></details><el-button @click="extract()">提取问题、资料和可用信息</el-button><el-button @click="extract(true)">重试未完成附件</el-button><section v-if="summary"><h3>提取结果</h3><div v-for="k in ['questions','materials','information']" :key="k"><h4>{{{questions:'问题',materials:'所需资料',information:'可用信息'}[k]}}</h4><p v-for="(item,i) in (summary[k]||summary.result?.[k]||[])" :key="i">{{item.text}}<small>{{item.source}} · {{item.evidence_zh}}</small></p></div><p>{{summary.error||summary.warning}}</p></section></article></template>

<OverviewDetail v-if="page==='follow_up'&&route.query.view!=='contacts'&&d.mail_review" :data="d.mail_review"/>
<template v-if="page==='follow_up'&&route.query.view==='contacts'">
 <el-alert title="此处按已整理的联系人结果汇总，不代表全部来信数量；待整理来信请在邮件信息视图查看。" type="info" :closable="false"/><p><RouterLink to="/inbox/follow-up">← 返回可用邮件信息</RouterLink></p>
 <div class="stats inbox-stats"><article><el-icon class="metric-icon"><ChatLineSquare/></el-icon><span>已回复客户</span><strong>{{d.result_count||0}}<em>位</em></strong><small>按收件邮箱与发件人汇总</small></article><article><el-icon class="metric-icon"><CircleCheck/></el-icon><span>已获得可用信息</span><strong>{{d.counts?.useful||0}}<em>组</em></strong><small>查看详情了解提取内容</small></article><article><el-icon class="metric-icon"><Timer/></el-icon><span>整理中 / 整理失败</span><strong>{{d.sync_pending||0}}<em>/ {{d.sync_failed||0}}</em></strong><small>连接异常 {{d.sync_errors||0}} 个账号</small></article></div>
 <div class="panel inbox-filter"><div class="panel-heading"><div><h2>客户回信</h2><small>同一客户的多封回信集中呈现</small></div><div class="toolbar-actions"><el-button :icon="Download" type="primary" @click="action('/inbox/exports')">整理并导出</el-button><el-button v-if="d.latest_export" @click="exportProgress">导出进度</el-button><a v-if="exportState?.status==='done'" :href="endpoint(`/inbox/exports/${d.latest_export.id}/download`)">下载中文导出</a></div></div>
 <FormPanel :key="route.fullPath" :fields="[{name:'account_id',label:'收件邮箱',value:d.account_id||'',options:[{value:'',label:'全部邮箱'},...accountOptions]},field('q','发件人或邮箱','text',d.search),{name:'information',label:'可用信息',value:d.information||'',options:[{value:'',label:'全部状态'},{value:'yes',label:'已获得'},{value:'no',label:'未获得'},{value:'unknown',label:'待核对'}]}]" submit="查询" @submit="router.push({path:route.path,query:{page:1,account_id:String($event.get('account_id')||''),q:String($event.get('q')||''),information:String($event.get('information')||'')}})"/>
 <pre v-if="exportState" class="export-status">{{exportState}}</pre>
 <DataTable :rows="replyTable" :columns="cols('account:收件邮箱,peer:发件人,reply_count:回信数,latest_reply:最近回复时间（UTC）,questions_count:问题数,materials_count:资料数,information_label:可用信息')"><template #actions="{row}"><RouterLink class="detail-link" :to="replyPath(row)"><el-icon><View/></el-icon>详情</RouterLink></template></DataTable>
 </div>
</template>
<template v-if="page==='follow_up_detail' && d.contact">
 <div class="back-link"><RouterLink to="/inbox/follow-up"><el-icon><ArrowLeft/></el-icon>返回收件箱</RouterLink></div>
 <article class="panel contact-profile"><div class="contact-avatar">{{d.contact.peer.slice(0,1).toUpperCase()}}</div><h2>{{d.contact.peer}}</h2><p>我方收件邮箱：{{d.contact.account}}</p><p>最近回复时间：{{d.contact.latest_reply}} UTC · 共 {{d.contact.reply_count}} 封回信</p></article>
 <div class="panel"><RouterLink :to="{path:'/landlord-knowledge',query:{mailbox:d.contact.account,landlord:d.contact.peer}}">查看这位房东的回复档案与条件依据</RouterLink></div>
 <div v-if="(d.rental_board_cases||d.rental_progress_cases)?.length>1" class="panel">
  <el-select :model-value="(d.rental_application_progress||d.rental_progress)?.progress.conversation_key || ''" aria-label="房源会话" placeholder="选择房源会话查看进度" @change="router.replace({path:route.path,query:{...route.query,conversation_key:$event}})">
   <el-option v-for="entry in (d.rental_board_cases||d.rental_progress_cases)" :key="entry.conversation_key" :value="entry.conversation_key" :label="[entry.property_id ? '房源 '+entry.property_id : '房源待确认',entry.case_id||entry.conversation_key].join(' · ')"/>
  </el-select>
 </div>
 <RentalProgress :key="d.contact.account_id+'-'+d.contact.peer+'-'+((d.rental_application_progress||d.rental_progress)?.progress.conversation_key||'')" :data="d.rental_application_progress||d.rental_progress||null" :events="d.rental_application_progress?.events||d.rental_progress_events||[]" :needs-selection="(d.rental_board_cases||d.rental_progress_cases)?.length>1 && !d.rental_application_progress && !d.rental_progress"/>
 <RentalApplication v-if="d.rental_application_cases?.length" :cases="d.rental_application_cases" :selected-key="d.rental_application_progress?.progress.conversation_key" @select="router.replace({path:route.path,query:{...route.query,conversation_key:$event}})"/>
 <div class="stats extraction-stats"><article v-for="category in factSections" :key="category.key"><strong>{{d.contact[category.key]?.length||0}}</strong><span>{{category.label}}{{category.key==='information'?' · '+informationLabel(d.contact):''}}</span><el-button :icon="Search" type="primary" plain :aria-label="'查询'+category.label" @click="openFacts(category.key)">查询</el-button></article></div>
 <div class="original-mails-heading"><h2>邮件往来原文</h2><small>左侧为我方发信，右侧为客户回信及附件 · 共 {{d.contact.replies?.length||0}} 封回信</small></div>
 <OriginalMail v-for="(reply,i) in d.contact.replies" :key="d.contact.account_id+'-'+reply.validity+'-'+reply.uid" :account-id="d.contact.account_id" :reply="reply" :initially-open="i===0"/>
 <el-dialog v-model="factDialog" :title="factTitle" width="min(760px, calc(100vw - 32px))" class="fact-dialog" append-to-body>
  <p class="fact-dialog-context">{{d.contact.peer}} · 汇总 {{d.contact.reply_count}} 封回信</p>
  <div class="fact-dialog-list"><article v-for="(item,i) in d.contact[factCategory]" :key="i" class="fact-result-card"><div class="fact-result-number">{{Number(i)+1}}</div><div><h3>{{item.text}}</h3><p v-if="item.evidence_zh||item.evidence">{{item.evidence_zh||item.evidence}}</p><small>{{item.source||'邮件正文'}}<span v-if="item.date"> · {{item.date}} UTC</span></small></div></article><el-empty v-if="!d.contact[factCategory]?.length" :description="d.contact.unprocessed?'部分回信尚未完成整理，暂无相关内容':'未提取到相关内容'" :image-size="80"/></div>
  <el-alert v-if="d.contact.unprocessed" title="部分回信尚未完成整理，当前展示已有结果。" type="info" show-icon :closable="false"/>
  <div v-if="d.contact.warnings?.length" class="fact-warnings"><p v-for="(w,i) in d.contact.warnings" :key="i">{{w}}</p></div>
  <template #footer><el-button @click="factDialog=false">关闭</el-button></template>
 </el-dialog>
</template>
<PagePager v-if="paginatedPages.includes(page) && page!=='accounts' && (page!=='follow_up'||route.query.view==='contacts')" :page="d.page||1" :total="pageTotal" @change="goPage"/>
<div v-else-if="!paginatedPages.includes(page) && !['landlord_knowledge','overview_detail','rental_contacts'].includes(page) && pages>1" class="pagination"><el-pagination background :current-page="d.page||1" :page-count="pages" layout="prev, pager, next" @current-change="goPage"/><span>共 {{pages}} 页</span></div>
</section><footer>MailPilot 邮件管理平台<span>时间以 UTC 显示</span></footer></template>
