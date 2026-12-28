<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import PagePager from './PagePager.vue'
import {useRoute,useRouter} from 'vue-router'
import FormPanel,{type Field} from './FormPanel.vue'
import RentalApplication from './RentalApplication.vue'
import DataTable from './DataTable.vue'
import {endpoint,useSession} from './api'
const props=defineProps<{data:any,page:string}>(),route=useRoute(),router=useRouter(),session=useSession()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const view=computed(()=>['applications','tasks','materials','settings'].includes(String(route.query.view))?String(route.query.view):'all'),search=ref(''),casePage=ref(1)
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const states:Record<string,string>={open:'自动排程中',blocked:'等待条件或配置',queued:'已排队',sent:'已发送',done:'已处理',superseded:'已被新进展替代',cancelled:'已取消',uncertain:'投递待核对',exhausted:'本轮跟进已结束',following_up:'已安排到期核对'}
const taskNames:Record<string,string>={auto_fee:'自动议价',no_reply:'自动跟进',promise:'等待对方承诺',promise_followup:'承诺到期核对',condition:'协商前置条件',opening:'自动询价',auto_application:'自动申请',auto_documents:'自动补交材料',model_retry:'模型自动恢复',participant_confirmation:'自动确认新参与人',office_scope:'确认办公室归属'}
const materialNames:Record<string,string>={unclassified:'待识别文件',interior_video:'室内视频',exterior_video:'室外视频',company_sign_outdoor:'室外公司名视频',water_bill:'水账单',electricity_bill:'电账单',garbage_bill:'垃圾账单',internet_bill:'网费账单'}
const materialStates:Record<string,string>={promised:'对方承诺提供',received_unverified:'已收到，待解析',content_matched:'内容及地址已匹配，真实性未核验',needs_clarification:'自动请求补充',verified:'已核验',fulfilled:'对应材料已有内容匹配',rejected:'内容不符'}
const categories=[{value:'registration',label:'公司注册文件'},{value:'tax_letter',label:'税号文件'},{value:'guarantee',label:'担保文件'},{value:'proof_of_funds',label:'资金证明'}]
const roles=[{value:'tenant',label:'承租方B公司'},{value:'guarantor',label:'担保方A公司'}]
const applications=['application_preparing','awaiting_application_configuration','application_sent','awaiting_contract','awaiting_handover','leased']
const cases=computed(()=>props.data.cases||props.data.applications||[])
const visibleCases=cases
watch(()=>route.query.q,q=>{search.value=String(q||'')},{immediate:true})
function navigatePage(key:string,page:number){router.push({path:route.path,query:{...route.query,[key+'_page']:page}})}
function searchAll(){router.push({path:route.path,query:{...route.query,q:search.value.trim(),cases_page:1,tasks_page:1,materials_page:1,receipts_page:1,attachments_page:1,events_page:1}})}
const tasks=computed(()=>(props.data.tasks||[]).filter((t:any)=>!['handoff','fee_decision','human_reply','contact_review','return_question'].includes(t.kind)).map((t:any)=>({...t,kind_label:taskNames[t.kind]||t.kind,status_label:states[t.status]||t.status})))
const fields=(role:string):Field[]=>[['legal_name','公司法定名称'],['registration_number','注册编号'],['ein','税号'],['address','公司地址'],['business_activity','经营活动'],['contact_name','联系姓名'],['contact_email','联系邮箱'],['contact_phone','联系电话']].map(([key,label])=>({name:role+'_'+key,label,value:props.data.company_fields?.[role+'_'+key]||''}))
const operation=(path:string,values:Record<string,string>)=>{const f=new FormData();for(const [key,value]of Object.entries(values))f.set(key,value);emit('submit',path,f)}
const officeTitle=(item:any)=>{const name=item.office_reference||item.property_id||'';return /^(mail:|case:)/.test(name)?'办公室待确认':name||'办公室待确认'}
</script>
<template>
 <div class="panel" v-if="view!=='settings'"><el-input v-model="search" placeholder="查询全部记录" clearable @keyup.enter="searchAll"/><el-button @click="searchAll">查询全部记录</el-button></div>
 <el-alert :title="session.demo?'当前为隔离演练，所有进度和数量均不计入真实成交。':'系统按已配置边界自动推进；此处查看进度和一次性配置，无逐单人工审批。'" :type="session.demo?'warning':'info'" :closable="false"/>
 <template v-if="['all','applications'].includes(view)">
  <div class="stats"><article v-for="step in data.funnel||[]" :key="step.name"><strong>{{step.value}}</strong><span>{{step.name}}</span><small>{{step.basis}}</small></article></div>
  <div class="panel"><p>确认条件 → 自动协商 → 提交申请与补件 → 签约 → 付款 → 核验交付。每一步以实际发送记录及办理回执推进。</p></div>
  <el-empty v-if="!cases.length" description="暂无符合筛选的租赁会话"/>
  <article v-for="item in visibleCases" :key="item.id" class="panel"><h2>{{officeTitle(item)}}</h2><p>{{item.recipient}}</p><p><el-tag>{{item.automation?.phase_label||'自动核对条件'}}</el-tag> {{item.automation?.next_action}}</p><p v-if="item.next_task">下次处理：{{item.next_task.due_at}} UTC · {{taskNames[item.next_task.kind]||item.next_task.kind}} · {{states[item.next_task.status]||item.next_task.status}}</p><el-alert v-if="item.blockers?.length" :title="item.blockers.join('；')" type="warning" :closable="false"/><details><summary>条件、费用与原话依据</summary><RentalApplication :cases="[item]"/></details><RouterLink :to="'/inbox/follow-up/'+item.account_id+'/'+encodeURIComponent(item.recipient)">查看联系人流程图与完整往来</RouterLink></article>
  <PagePager v-if="data.pagination?.cases" :page="data.pagination.cases.page" :total="data.pagination.cases.total" label="办公室进度分页" @change="navigatePage('cases',$event)"/>
  <details v-if="view==='all'&&data.analytics" class="panel"><summary>全量案件阶段与未成交原因</summary><p>{{data.analytics.basis}}</p><DataTable :rows="data.analytics.phases||[]" :columns="cols('label:阶段,count:办公室数量')"/><h3>等待配置</h3><DataTable :rows="data.analytics.missing_configuration||[]" :columns="cols('reason:缺项,count:办公室数量')"/><h3>已记录的未成交原因</h3><DataTable :rows="data.analytics.loss_reasons||[]" :columns="cols('reason:原因,count:办公室数量')"/></details>
 </template>
 <template v-if="view==='tasks'"><PagePager v-if="data.pagination?.tasks" :page="data.pagination.tasks.page" :total="data.pagination.tasks.total" @change="navigatePage('tasks',$event)"/><h2>自动任务</h2><p>故障按问题队列自动重试；收到新进展后取消过时催问。投递结果不确定时保留待核对状态，避免重复发信。</p><DataTable :rows="tasks" :columns="cols('recipient:联系人,kind_label:自动事项,status_label:状态,due_at:下次处理UTC,attempts:执行次数,note:说明')"/><p><RouterLink to="/rental-ops">查看邮件故障及运行状态</RouterLink> · <a :href="endpoint('/rental-work/export')">导出完整处理记录</a></p></template>
 <template v-if="view==='materials'">
  <h2>我方申请文件</h2><p>公司资料可后补。文件按B公司承租、A公司担保分别保存；仅发送已授权且被实际申请要求的对应文件，版本变更或停用会阻止旧任务继续发送。</p>
  <details class="panel"><summary>添加可自动发送的公司文件</summary><FormPanel :fields="[{name:'role',label:'公司角色',options:roles,value:'tenant'},{name:'category',label:'文件类别',options:categories,value:'registration'},{name:'file',label:'文件（最大8MB）',type:'file',required:true},{name:'authorized',label:'允许系统按申请需求自动发送本文件',type:'checkbox',value:false}]" submit="保存授权文件" @submit="emit('submit','/rental-work/company-documents',$event)"/></details>
  <DataTable :rows="(data.company_documents||[]).map((d:any)=>({...d,role_label:roles.find(r=>r.value===d.role)?.label||d.role,category_label:categories.find(c=>c.value===d.category)?.label||d.category,enabled_label:d.enabled?'允许':'已停用'}))" :columns="cols('role_label:公司角色,category_label:类别,filename:文件,enabled_label:允许自动发送,created_at:保存时间')"><template #actions="{row}"><a :href="endpoint('/rental-work/company-documents/'+row.id+'/download')">下载</a><el-button v-if="row.enabled" text type="danger" @click="operation('/rental-work/company-documents/'+row.id+'/disable',{})">停止使用此版本</el-button></template></DataTable>
  <PagePager v-if="data.pagination?.materials" :page="data.pagination.materials.page" :total="data.pagination.materials.total" @change="navigatePage('materials',$event)"/><h2>房东发来的材料</h2><p>承诺、收到、内容匹配、真实性核验分别记录。没有实际视频核验服务时，不把视频文件名当作已拍到室内外或公司名。</p><DataTable :rows="(data.materials||[]).map((m:any)=>({...m,type_label:materialNames[m.material_type]||m.material_type,status_label:materialStates[m.status]||m.status}))" :columns="cols('case_id:办公室案件,type_label:材料,status_label:处理状态,filename:文件,note:说明')"><template #actions="{row}"><a v-if="row.attachment_id" :href="endpoint('/rental-work/materials/'+row.id+'/download')">原文件</a></template></DataTable>
  <PagePager v-if="data.pagination?.receipts" :page="data.pagination.receipts.page" :total="data.pagination.receipts.total" @change="navigatePage('receipts',$event)"/><h2>已核对的办理回执</h2><DataTable :rows="data.receipts||[]" :columns="cols('case_id:办公室案件,kind:办理事项,provider:连接服务,external_id:回执编号,created_at:记录时间')"/>
 </template>
 <template v-if="view==='settings'">
  <h2>一次性执行设置</h2><p>月租上限5000美元；视频门牌合计不超过100美元一次，代收拍照合计不超过100美元/月；其他费用未授权时自动协商，不擅自承诺。</p>
  <FormPanel :key="JSON.stringify(data.autonomy_policy)" title="议价范围与申请文字" :fields="[{name:'service_offer',label:'服务优先还价 USD',type:'number',value:data.autonomy_policy?.service_offer??50},{name:'video_total_limit',label:'视频及门牌一次性总上限 USD',type:'number',value:data.autonomy_policy?.video_total_limit??100},{name:'mail_monthly_limit',label:'代收拍照每月总上限 USD',type:'number',value:data.autonomy_policy?.mail_monthly_limit??100},{name:'company_profile',label:'允许自动发送的真实公司申请文字（可后补）',type:'textarea',value:data.autonomy_policy?.company_profile||''}]" submit="保存执行参数" @submit="emit('submit','/rental-work/autonomy-policy',$event)"/>
  <details v-for="role in roles" :key="role.value" class="panel"><summary>{{role.label}}：表格填写信息（可后补）</summary><p>只填写已确认的真实资料。支持可填写PDF及带明确字段标记的Word申请表；签名字段保持未签署，等待已授权的签约服务。</p><FormPanel :fields="fields(role.value)" submit="保存公司信息" @submit="emit('submit','/rental-work/company-fields',$event)"/></details>
  <details class="panel"><summary>地区、面积与沟通偏好</summary><FormPanel :fields="[{name:'search_area',label:'找房地区',value:data.preferences?.search_area||''},{name:'office_size',label:'面积要求（含单位）',value:data.preferences?.office_size||''},{name:'viewing_availability',label:'可看房时间（含时区，可留空）',value:data.preferences?.viewing_availability||''}]" submit="保存偏好" @submit="emit('submit','/rental-work/preferences',$event)"/></details>
  <div class="panel"><p>无回复跟进：{{data.followup_enabled?'开启':'暂停'}}；按对方时区及承诺期限执行，默认48小时、最多2封。</p><el-button @click="operation('/rental-work/followup',{enabled:data.followup_enabled?'0':'1'})">{{data.followup_enabled?'暂停':'开启'}}自动跟进</el-button></div>
  <h2>办理服务连接状态</h2><DataTable :rows="data.execution_services||[]" :columns="cols('name:环节,provider:服务,detail:状态')"/>
 </template>
</template>
