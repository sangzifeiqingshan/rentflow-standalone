<script setup lang="ts">
import {onBeforeUnmount,ref,watch} from 'vue'
import {ArrowDown,ArrowUp,Document,Download,Refresh,Promotion,ChatDotRound} from '@element-plus/icons-vue'
import {readPage,endpoint} from './api'
import {californiaTime} from './time'
const props=defineProps<{accountId:number,reply:Record<string,any>,initiallyOpen?:boolean}>()
const expanded=ref(false),loading=ref(false),error=ref(''),detail=ref<Record<string,any>|null>(null)
const linkedMail=ref<Record<string,any>|null>(null)
let controller:AbortController|undefined
async function load(){
 if(loading.value)return
 controller?.abort();const current=controller=new AbortController();loading.value=true;error.value=''
 try{
  const query=new URLSearchParams({account_id:String(props.accountId),uid:String(props.reply.uid),validity:String(props.reply.validity)})
  const result=await readPage(`/inbox?${query}`,current.signal)
  if(current.signal.aborted)return
  if(result.redirect)throw Error('登录已过期，请刷新页面后重新登录。')
  const data=result.data||{}
  if(data.load_error||data.detail_error)throw Error(data.load_error||data.detail_error)
  if(!data.detail||Number(data.detail.uid)!==Number(props.reply.uid)||Number(data.validity)!==Number(props.reply.validity))throw Error('未能读取这封原邮件，请重新加载。')
  detail.value=data.detail
  linkedMail.value=data.linked_mail||null
 }catch(e:any){if(e.name!=='AbortError'&&!current.signal.aborted)error.value=e.message||'原邮件读取失败，请重试。'}
 finally{if(controller===current)loading.value=false}
}
function toggle(){expanded.value=!expanded.value;if(expanded.value&&!detail.value)load()}
function sizeLabel(bytes:any){return typeof bytes==='number'?(bytes>=1048576?`${(bytes/1048576).toFixed(1)} MB`:`${Math.max(1,Math.ceil(bytes/1024))} KB`):''}
watch([()=>props.accountId,()=>props.reply.uid,()=>props.reply.validity],()=>{
 controller?.abort();loading.value=false;detail.value=null;linkedMail.value=null;error.value='';expanded.value=!!props.initiallyOpen
 if(expanded.value)load()
},{immediate:true})
onBeforeUnmount(()=>controller?.abort())
</script>
<template>
 <article class="panel original-mail">
  <div class="original-mail-heading"><div><h3>{{detail?.subject||reply.subject||'（无主题）'}}</h3><p>{{detail?.sender||reply.sender||reply.peer}}<span> · {{(detail?.date||reply.date)?californiaTime(detail?.date||reply.date)+' 加州时间':'时间未知'}}</span></p></div><el-button text :icon="expanded?ArrowUp:ArrowDown" @click="toggle" :aria-expanded="expanded">{{expanded?'收起原文':'展开原文'}}</el-button></div>
  <div v-if="expanded" class="original-mail-content">
   <p v-if="loading" role="status" class="mail-loading">正在读取原邮件…</p>
   <div v-else-if="error" class="mail-read-error"><el-alert :title="error" type="error" show-icon :closable="false"/><el-button :icon="Refresh" @click="load">重新加载</el-button></div>
   <div v-else-if="detail" class="mail-comparison">
    <section class="mail-pane outgoing-pane" aria-label="我方发送的邮件"><div class="mail-pane-title"><el-icon><Promotion/></el-icon><h4>我方发送的邮件</h4><el-tag size="small" effect="plain">发信原文</el-tag></div>
     <template v-if="linkedMail?.parent"><div class="mail-envelope"><h4>{{linkedMail.parent.subject||'（无主题）'}}</h4><p>发件人：{{linkedMail.parent.from||'—'}}</p><p>收件人：{{linkedMail.parent.to||'—'}}</p><p>发送时间：{{linkedMail.parent.sent_at||'未知'}} UTC</p></div><el-alert v-if="linkedMail.match==='reference'" title="这是邮件线程中关联的历史发信，未能确认客户直接回复的是此封邮件。" type="info" show-icon :closable="false"/><pre class="original-mail-body outgoing-mail-body">{{linkedMail.parent.body||'（未保存发信正文）'}}</pre></template>
     <el-empty v-else description="未找到可确认关联的我方发信" :image-size="65"/>
    </section>
    <section class="mail-pane incoming-pane" aria-label="客户回复与附件"><div class="mail-pane-title"><el-icon><ChatDotRound/></el-icon><h4>客户回复与附件</h4><el-tag size="small" type="success" effect="plain">回信原文</el-tag></div><div class="mail-envelope"><h4>{{detail.subject||'（无主题）'}}</h4><p>发件人：{{detail.sender||reply.sender||reply.peer||'—'}}</p><p>回复时间：{{(detail?.date||reply.date)?californiaTime(detail?.date||reply.date)+' 加州时间':'未知'}}</p></div>
    <pre class="original-mail-body">{{detail.body||'（此邮件没有可显示的正文）'}}</pre>
    <el-alert v-if="detail.truncated" title="正文过长，当前仅显示部分内容。" type="warning" :closable="false"/>
    <div class="original-attachments"><h4><el-icon><Document/></el-icon>邮件附件 <span>{{detail.attachments?.length||0}}</span></h4><div v-if="detail.attachments?.length" class="attachment-list"><a v-for="(a,i) in detail.attachments" :key="a.index??i" class="attachment-file" :href="endpoint(`/inbox/${accountId}/messages/${reply.uid}/attachments/${a.index??i}?validity=${reply.validity}`)"><el-icon class="attachment-file-icon"><Document/></el-icon><span class="attachment-file-name">{{a.filename||a.name||'附件'}}<small>{{sizeLabel(a.size)}}</small></span><el-icon><Download/></el-icon></a></div><p v-else class="no-attachments">此邮件没有附件</p></div>
    </section>
   </div>
  </div>
 </article>
</template>
