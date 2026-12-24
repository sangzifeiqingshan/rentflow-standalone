<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {TrendCharts,CircleCheck,Search} from '@element-plus/icons-vue'
import DataTable from './DataTable.vue'
import type {RentalProgressView,ProgressEvent} from './rentalProgress'
const props=defineProps<{data?:RentalProgressView|null,events?:ProgressEvent[],needsSelection?:boolean}>()
const showDetails=ref(false)
const selectedStage=ref('')
const stages=[['quote','报价'],['rental_guarantee','出租 / 担保'],['bills','账单'],['video','房屋视频'],['door_sign','门口视频'],['payment','付款'],['receipt','回执']]
const states:Record<string,string>={pending:'待处理',requested:'已请求',in_progress:'处理中',waiting_customer:'等待客户回复',received:'已收到',completed:'已完成',not_required:'无需提供',blocked:'受阻',handoff:'人工处理',active:'进行中',waiting:'等待中',failed:'失败',unknown:'待同步'}
const items:Record<string,string>={quote:'报价',rental:'出租确认',guarantee:'担保方案',bills:'账单',video:'房屋视频',door_sign_video:'门口视频',tip_bills:'账单补偿',tip_video:'视频补偿',payment:'付款',payment_receipt:'付款回执'}
const artifactNames:Record<string,string>={utility_bill:'水电账单',internet_bill:'网费账单',garbage_bill:'垃圾账单',video:'房屋视频',door_sign_video:'门口视频',payment_receipt:'付款回执'}
const branches:Record<string,string>={direct:'直接提供',tip_required:'需补偿',tip_negotiating:'补偿协商中',tip_agreed:'补偿已谈妥',refused_even_with_tip:'仍拒绝提供',county_backup:'其他渠道补充',manual:'人工补录'}
const actors:Record<string,string>={ai:'AI',manual:'人工',finance:'财务',system:'系统'}
const eventNames:Record<string,string>={status_changed:'状态变更',update_recorded:'信息更新',branch_changed:'获取方式变更',manual_update:'补录资料'}
const connected=computed(()=>!!props.data?.progress?.conversation_key)
const progress=computed(()=>props.data?.progress)
const percent=computed(()=>{
 const value=progress.value?.progress_percent
 if(!connected.value || value==null || value==='')return null
 const n=Number(value);return Number.isFinite(n)&&n>=0&&n<=100?n:null
})
const stageRows=computed(()=>stages.map(([key,label])=>({key,label,status:connected.value?(props.data?.stages?.find(s=>s.stage===key)?.status||'unknown'):'unconnected'})))
const stageName=computed(()=>stages.find(([key])=>key===progress.value?.current_stage)?.[1]||(progress.value?.current_stage==='completed'?'流程已完成':'待同步'))
const artifactRows=computed(()=>(props.data?.artifacts||[]).map(a=>({...a,name:artifactNames[a.artifact_type]||a.artifact_type,status_label:states[a.status]||a.status,branch_label:branches[a.branch||'']||a.branch||'—',file_label:a.file_name||'—',verified_label:a.verified?'已核验':'未核验'})))
const eventsList=computed(()=>props.events||[])
const stageItems:Record<string,string[]>={quote:['quote'],rental_guarantee:['rental','guarantee'],bills:['bills','tip_bills'],video:['video','tip_video'],door_sign:['door_sign_video','tip_video'],payment:['payment'],receipt:['payment_receipt']}
const artifactStages:Record<string,string>={utility_bill:'bills',internet_bill:'bills',garbage_bill:'bills',video:'video',door_sign_video:'door_sign',payment_receipt:'receipt'}
const stageDetail=computed(()=>stageRows.value.find(stage=>stage.key===(selectedStage.value||progress.value?.current_stage)))
const stageArtifacts=computed(()=>artifactRows.value.filter(a=>(a.stage||artifactStages[a.artifact_type])===stageDetail.value?.key))
const stageEvents=computed(()=>eventsList.value.filter(event=>{
 const key=stageDetail.value?.key
 return !!key && (event.artifact_type ? artifactStages[event.artifact_type]===key : stageItems[key].includes(event.item||''))
}))
const stageStatuses=computed(()=>(stageItems[stageDetail.value?.key||'']||[]).flatMap(item=>{
 const status=progress.value?.statuses?.[item]
 return status ? [{item,status}] : []
}))
const latestStageEvidence=computed(()=>[...stageEvents.value].reverse().find(event=>event.evidence))
const emptyTitle=computed(()=>props.needsSelection?'请选择房源会话':'暂无进度记录')
const eventChanges=(event:ProgressEvent)=>[
 ...(event.old_status!==event.new_status?[[event.old_status,event.new_status]]:[]),
 ...(event.old_branch!==event.new_branch?[[event.old_branch,event.new_branch]]:[]),
]
const sources:Record<string,string>={email_attachment:'邮件附件',customer_link:'客户链接',feishu_receipt:'飞书回执',manual:'人工登记'}
const stageFacts=computed(()=>{
 const facts=progress.value?.facts
 if(!facts)return []
 switch(stageDetail.value?.key){
  case 'quote':return facts.quote==null?[]:[['报价金额',[facts.quote,facts.quote_currency].filter(v=>v!==''&&v!=null).join(' ')]]
  case 'rental_guarantee':return [
   ...(facts.rental==null?[]:[['出租意愿',facts.rental?'同意出租':'当前条件下不同意出租']]),
   ...(facts.guarantee?[['担保方案',facts.guarantee==='either'?'A 或 B':facts.guarantee]]:[]),
  ]
  case 'payment':return facts.payment?[['租金付款安排',facts.payment==='skipped'?'明确无需预付':facts.payment]]:[]
  case 'receipt':return facts.payment_receipt==null?[]:[['回执编号',String(facts.payment_receipt)]]
  default:return []
 }
})
const label=(value?:string)=>value?(states[value]||branches[value]||value):'—'
watch(()=>props.data?.progress?.conversation_key,()=>{showDetails.value=false;selectedStage.value=''})
</script>
<template>
 <article class="panel rental-progress" aria-label="租赁业务进度">
  <div class="panel-heading rental-progress-heading"><div class="rental-progress-title"><span class="rental-progress-symbol"><el-icon><TrendCharts/></el-icon></span><div><h2>租赁业务进度</h2><small>阶段记录与资料收集概览</small></div></div><div class="toolbar-actions"><el-tag :type="connected?'primary':'info'" effect="light" round>{{connected?'进度已记录':emptyTitle}}</el-tag><el-button :icon="Search" :disabled="!connected" @click="showDetails=true">查询记录</el-button></div></div>
  <div class="rental-progress-overview"><div><span>当前阶段</span><strong>{{connected?stageName:emptyTitle}}</strong><small>{{connected?(states[progress?.overall_status||'']||'待同步'):(needsSelection?'选择后仅显示该会话的资料与记录':'此联系人尚无已保存的租赁进度')}}</small></div><div class="rental-progress-bar"><div class="rental-progress-bar-label"><span>整体进度</span><strong>{{percent===null?'—':percent+'%'}}</strong></div><div v-if="percent!==null" class="rental-progress-track" role="progressbar" aria-label="租赁整体进度" :aria-valuenow="percent" :aria-valuemin="0" :aria-valuemax="100"><span :style="{width:percent+'%'}"/></div><div v-else class="rental-progress-track is-unconnected"/></div></div>
  <ol class="rental-stage-list"><li v-for="(stage,i) in stageRows" :key="stage.key" :class="['rental-stage','stage-'+stage.status,{'stage-current':connected&&progress?.current_stage===stage.key}]">
   <span class="rental-stage-number"><el-icon v-if="['completed','not_required'].includes(stage.status)"><CircleCheck/></el-icon><template v-else>{{i+1}}</template></span>
   <div><button v-if="connected" type="button" class="rental-stage-button" :aria-pressed="stageDetail?.key===stage.key" @click="selectedStage=stage.key">{{stage.label}}</button><strong v-else>{{stage.label}}</strong><small>{{stage.status==='unconnected'?'暂无记录':label(stage.status)}}</small></div>
  </li></ol>
  <section v-if="stageDetail" class="rental-node-detail" aria-label="阶段详情">
   <h3>{{stageDetail.label}} · {{label(stageDetail.status)}}</h3>
   <ul v-if="stageStatuses.length || stageFacts.length">
    <li v-for="entry in stageStatuses" :key="entry.item">{{items[entry.item]}}：{{label(entry.status)}}</li>
    <li v-for="[name,value] in stageFacts" :key="name">{{name}}：{{value}}</li>
   </ul>
   <ul v-if="stageArtifacts.length">
    <li v-for="a in stageArtifacts" :key="a.artifact_type">
     <strong>{{a.name}}</strong>：{{a.status_label}}<template v-if="a.branch"> · {{a.branch_label}}</template><template v-if="a.status==='received' || a.verified"> · {{a.verified_label}}</template>
     <p v-if="a.branch_note || a.notes">{{[a.branch_note,a.notes].filter(Boolean).join(' · ')}}</p>
     <p v-if="a.tip_amount!=null">记录的补偿金额：{{a.tip_amount}}</p>
     <p v-if="a.file_name || a.source || a.received_at">{{[a.file_name,sources[a.source||'']||a.source,a.received_at ? a.received_at+' UTC' : ''].filter(Boolean).join(' · ')}}</p>
     <p v-if="a.evidence">依据：{{a.evidence}}</p>
    </li>
   </ul>
   <p v-if="!stageStatuses.length && !stageFacts.length && !stageArtifacts.length">暂无该阶段的详细记录。</p>
   <p v-if="latestStageEvidence">记录依据：{{latestStageEvidence.evidence}} · {{actors[latestStageEvidence.actor||'']||'系统'}}<template v-if="latestStageEvidence.created_at"> · {{latestStageEvidence.created_at}} UTC</template></p>
  </section>
  <div v-if="connected" class="rental-progress-footer"><span v-if="progress?.next_item">下一事项：{{items[progress.next_item]||progress.next_item}}</span><span v-if="progress?.updated_at">更新于 {{progress.updated_at}} UTC</span></div>
 </article>
 <el-dialog v-model="showDetails" title="租赁业务进度记录" width="min(1060px, calc(100vw - 32px))" class="rental-progress-dialog" append-to-body>
  <div class="rental-case-meta"><span v-if="progress?.case_id">案件：{{progress.case_id}}</span><span v-if="progress?.recipient">客户：{{progress.recipient}}</span><span>当前阶段：{{stageName}}</span></div>
  <el-alert v-if="progress?.blocked_reason" :title="'受阻原因：'+progress.blocked_reason" type="warning" :closable="false" show-icon/>
  <h3>资料收集状态</h3><DataTable :rows="artifactRows" :columns="[{key:'name',label:'资料类型'},{key:'status_label',label:'当前状态'},{key:'branch_label',label:'获取方式'},{key:'file_label',label:'文件名'},{key:'verified_label',label:'核验状态'}]"/>
  <h3>流转记录</h3><div v-if="eventsList.length" class="rental-event-list"><article v-for="(event,i) in eventsList" :key="event.id??i" class="rental-event"><span class="rental-event-dot"/><div><h4>{{eventNames[event.event_type]||event.event_type}}<span v-if="event.artifact_type||event.item"> · {{artifactNames[event.artifact_type||'']||items[event.item||'']||event.item||event.artifact_type}}</span></h4><p v-for="([before,after],changeIndex) in eventChanges(event)" :key="changeIndex">{{label(before)}} → {{label(after)}}</p><p v-if="event.evidence" class="rental-event-evidence">{{event.evidence}}</p><small>{{actors[event.actor||'']||event.actor||'系统'}} · {{event.created_at||'时间未知'}} UTC</small></div></article></div><el-empty v-else description="暂无流转记录" :image-size="65"/>
  <template #footer><el-button @click="showDetails=false">关闭</el-button></template>
 </el-dialog>
</template>
