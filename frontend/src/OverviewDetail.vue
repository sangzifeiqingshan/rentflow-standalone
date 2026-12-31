<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useRoute,useRouter} from 'vue-router'
import DataTable from './DataTable.vue'
import PagePager from './PagePager.vue'
import {readPage} from './api'
import {californiaTime} from './time'
const props=defineProps<{data:any}>(),router=useRouter(),query=ref(''),selected=ref<any>(null),thread=ref<any>(null)
const route=useRoute()
const views=[['all','全部来信','包含业务来信（同一联系人合并为一行）、退信和自动通知'],['useful','可用信息','有业务正文，可查看并继续跟进；同一联系人合并为一行'],['archived','已归档通知','退信和纯自动通知逐封保留，日常无需关注']]
function choose(view:string){router.push({path:route.path,query:{view,page:1}})}
function openThread(row:any){thread.value=row}
const detailLoading=ref(false)
async function openDetail(row:any){
 selected.value=row
 if(props.data.metric!=='replies')return
 detailLoading.value=true
 try{const result=await readPage('/overview/replies/'+row.id+'/detail');if(selected.value?.id===row.id)selected.value={...row,...result}}
 catch(e:any){if(selected.value?.id===row.id)selected.value={...row,body_error:e.message}}
 finally{detailLoading.value=false}
}
watch(()=>props.data.query,v=>query.value=v||'',{immediate:true})
watch(()=>props.data.metric,()=>selected.value=null)
const contact=computed(()=>['pending','contacted'].includes(props.data.metric))
const columns=computed(()=>{
 if(props.data.columns)return props.data.columns
 const fields=contact.value?'email:联系邮箱,names:姓名,companies:公司,label:备注,timezone:时区,sent_count:成功发信数,last_sent_at:最近发信（UTC）':props.data.metric==='replies'?'id:ID,review_label:邮件判定,business_category_label:业务分类,sender:联系人,account_email:我方邮箱,subject:主题,processing_label:自动处理进度,received_at:收件时间（加州时间）,message_count_label:来信数':'id:ID,recipients:收件人,account_email:发件邮箱,subject:主题,status:状态,attempts:尝试次数,sent_at:成功时间（UTC）,error_message:说明'
 return fields.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
})
const displayRows=computed(()=>(props.data.rows||[]).map((r:any)=>({...r,_key:r.group_key||r.email||String(r.source_type||'')+r.id,message_count_label:r.message_count?'共 '+r.message_count+' 封':'',received_at:r.received_at?californiaTime(r.received_at):r.received_at})))
function search(page=1){router.push({path:props.data.metric==='replies'?route.path:'/overview/'+props.data.metric,query:{...route.query,q:query.value||undefined,view:props.data.view,date:props.data.date||undefined,page}})}
</script>
<template>
 <div class="back-link"><RouterLink to="/">← 返回概览</RouterLink></div>
 <div v-if="data.metric==='replies'" class="review-stats">
  <button v-for="[key,label,description] in views" :key="key" type="button" :class="{active:data.view===key}" @click="choose(key)"><span>{{label}}</span><strong>{{data.review_counts?.[key]||0}}<small> 条</small></strong><p>{{description}}</p><p v-if="key==='archived'&&data.archive_breakdown">退信 {{data.archive_breakdown.bounce}} · 自动通知 {{data.archive_breakdown.automatic}} · 已停止联系 {{data.archive_breakdown.stopped}}</p><span>查看明细 →</span></button>
 </div>
 <p v-if="data.metric==='replies'"><el-button text type="primary" @click="choose('pending')">待整理业务邮件 {{data.review_counts?.pending||0}} 条（暂不算无效）</el-button> · <RouterLink to="/inbox/follow-up?view=contacts">按联系人查看往来与流程</RouterLink></p>
 <p v-if="data.metric==='replies'&&data.business_category_counts" class="muted">业务分类：<template v-for="(label,key) in data.business_category_labels" :key="key"><span>{{label}} {{data.business_category_counts[key]||0}} 条 · </span></template>可用信息数为有业务正文的来信记录数，不是合格房源数。</p>
 <section class="panel"><h2>{{data.label}} <span class="overview-total">{{data.total??0}} {{data.unit||''}}</span><span v-if="data.message_total!=null" class="overview-total">共 {{data.message_total}} 封来信</span></h2><p v-if="data.date">加州日期：{{data.date}} · America/Los_Angeles</p><p>{{data.definition}}</p>
  <RouterLink v-if="data.metric==='records'" to="/overview/cancelled">查看已取消历史任务（不会发送）</RouterLink>
  <form class="overview-search" @submit.prevent="search()"><el-input v-model="query" placeholder="搜索邮箱、发件人或主题" clearable aria-label="搜索明细"/><el-button native-type="submit" type="primary">查询</el-button></form>
 </section>
 <DataTable :rows="displayRows" :columns="columns"><template #actions="{row}">
  <template v-if="row.detail_href"><RouterLink :to="row.detail_href">查看详情</RouterLink><el-button v-if="(row.messages?.length||0)>1" text type="primary" @click="openThread(row)">全部 {{row.messages.length}} 封</el-button></template>
  <RouterLink v-else-if="contact" :to="{path:'/rental-contacts',query:{q:row.email}}">联系人资料</RouterLink>
 <template v-else-if="data.metric==='replies'"><RouterLink :to="'/inbox/replies/'+row.id">查看详情</RouterLink><el-button v-if="(row.messages?.length||0)>1" text type="primary" @click="openThread(row)">全部 {{row.messages.length}} 封</el-button></template><el-button v-else text type="primary" @click="openDetail(row)">查看详情</el-button>
 </template></DataTable>
 <PagePager :page="data.page||1" :total="data.total||0" @change="search"/>
 <el-dialog :model-value="!!selected" @close="selected=null" title="邮件详情" width="min(850px,94vw)">
  <template v-if="selected"><h3>{{selected.subject}}</h3><p>我方邮箱：{{selected.account_email}}</p><p>联系人：{{selected.recipients||selected.sender}}</p>
   <template v-if="data.metric==='replies'">
    <p>邮件判定：{{selected.review_label||selected.message_kind||'正在识别'}}</p><p v-if="selected.business_category_label">业务分类：{{selected.business_category_label}} · {{selected.business_category_reason}}</p><p>{{selected.review_reason}}</p><p>处理进度：{{selected.processing_label||'正在读取'}}</p>
    <p v-if="selected.status==='retrying'&&selected.next_retry_at">计划继续处理时间：{{selected.next_retry_at}} UTC</p>
    <RouterLink :to="selected.progress_href||'/inbox/replies/'+selected.id+'#contact-progress'">查看该联系人的租赁进度</RouterLink>
    <p v-if="selected.message_id">Message-ID：{{selected.message_id}}</p>
    <p v-if="selected.inbox_href"><RouterLink :to="selected.inbox_href">打开此邮箱的原邮件</RouterLink></p>
    <h4>收到的邮件原文</h4><p v-if="detailLoading">正在读取原邮件，请稍候…</p>
    <el-alert v-if="selected.body_error" :title="selected.body_error" type="warning" :closable="false"/>
    <pre>{{selected.question||(detailLoading?'正在读取…':selected.body_error?'原文暂未取回，请打开邮箱查看或重新点击详情重试。':'邮件未提供可显示的正文。')}}</pre>
    <small v-if="selected.body_source">来源：{{selected.body_source}}</small>
    <h4>{{selected.status==='replied'?'我方已提交的回复':selected.status==='uncertain'?'已保存的回复内容（投递结果未确认）':'我方回复内容'}}</h4><pre>{{selected.reply_body||(selected.status==='ignored'?'该邮件已忽略，系统未向对方发送回复。':'尚未生成或发送回复。')}}</pre>
    <el-alert v-if="selected.status==='uncertain'" title="系统曾进入发送阶段，但尚无最终投递凭据；这不是等待人工审核。邮件可能已提交，核对前保留原记录，不重复发送。" type="warning" :closable="false"/>
   </template>
   <template v-else><h4>发送正文</h4><pre>{{selected.body}}</pre><p>计划时间：{{selected.scheduled_at}} UTC</p><p>服务器接收时间：{{selected.sent_at||'尚无'}} UTC</p><p v-if="selected.delivery_stage==='unknown'">投递结果待核对，不能当成确定失败。</p></template>
   <p v-if="selected.error_message">{{selected.error_message}}</p>
  </template>
 </el-dialog>
 <el-dialog :model-value="!!thread" @close="thread=null" :title="thread?('该联系人共 '+thread.messages.length+' 封来信'):''" width="min(850px,94vw)">
  <template v-if="thread">
   <p>联系人：{{thread.sender}} · 我方邮箱：{{thread.account_email}}</p>
   <p class="muted">列表行展示最近一封（#{{thread.id}}）的判定与进度；下方按从新到旧列出该联系人的全部来信，点击编号可打开单封详情与原回复。</p>
   <article v-for="mail in thread.messages" :key="mail.id" class="thread-mail">
    <h4><RouterLink :to="'/inbox/replies/'+mail.id">#{{mail.id}} {{mail.subject||'（无主题）'}}</RouterLink></h4>
    <p>{{mail.received_at?californiaTime(mail.received_at):'—'}} 加州时间 · {{mail.review_label}}<template v-if="mail.business_category_label"> · {{mail.business_category_label}}</template> · {{mail.processing_label}}</p>
    <p v-if="mail.preview" class="muted">{{mail.preview}}</p>
   </article>
  </template>
 </el-dialog>
</template>
<style scoped>
.overview-total{display:inline-block;margin-left:12px;color:#3556e8}.overview-search{display:flex;gap:12px;margin-top:18px;max-width:680px}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto}h4{margin-top:20px}.thread-mail{border-top:1px solid #eef1f6;padding:12px 0}.thread-mail h4{margin:0 0 6px}.muted{color:#65758d}
</style>
<style scoped>
.review-stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:20px;margin-bottom:18px}.review-stats button{background:white;border:1px solid #dfe5f1;border-radius:14px;padding:24px;text-align:left;cursor:pointer;color:#172d50;font:inherit}.review-stats button.active{border-color:#3c58ee;background:#f4f6ff}.review-stats strong{display:block;font-size:32px;margin:14px 0}.review-stats small,.review-stats p{font-size:13px;color:#65758d}.review-stats button>span:last-child{color:#3556e8}@media(max-width:760px){.review-stats{grid-template-columns:1fr}}
</style>
