<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useRouter} from 'vue-router'
import DataTable from './DataTable.vue'
import PagePager from './PagePager.vue'
import {readPage} from './api'
const props=defineProps<{data:any}>(),router=useRouter(),query=ref(''),selected=ref<any>(null)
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
 const fields=contact.value?'email:联系邮箱,names:姓名,companies:公司,label:备注,timezone:时区,sent_count:成功发信数,last_sent_at:最近发信（UTC）':props.data.metric==='replies'?'id:ID,message_kind:邮件类型,sender:联系人,account_email:我方邮箱,subject:主题,status:处理状态,received_at:收件时间（UTC）':'id:ID,recipients:收件人,account_email:发件邮箱,subject:主题,status:状态,attempts:尝试次数,sent_at:成功时间（UTC）,error_message:说明'
 return fields.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
})
function search(page=1){router.push({path:'/overview/'+props.data.metric,query:{q:query.value||undefined,page}})}
</script>
<template>
 <div class="back-link"><RouterLink to="/">← 返回概览</RouterLink></div>
 <section class="panel"><h2>{{data.label}} <span class="overview-total">{{data.total??0}}</span></h2><p>{{data.definition}}</p>
  <RouterLink v-if="data.metric==='records'" to="/overview/cancelled">查看已取消历史任务（不会发送）</RouterLink>
  <form class="overview-search" @submit.prevent="search()"><el-input v-model="query" placeholder="搜索邮箱、姓名、公司或主题" clearable aria-label="搜索明细"/><el-button native-type="submit" type="primary">查询</el-button></form>
 </section>
 <DataTable :rows="(data.rows||[]).map((r:any)=>({...r,_key:r.email||r.id}))" :columns="columns"><template #actions="{row}">
  <RouterLink v-if="contact" :to="{path:'/rental-contacts',query:{q:row.email}}">联系人资料</RouterLink>
 <el-button v-else text type="primary" @click="openDetail(row)">查看详情</el-button>
 </template></DataTable>
 <PagePager :page="data.page||1" :total="data.total||0" @change="search"/>
 <el-dialog :model-value="!!selected" @close="selected=null" title="邮件详情" width="min(850px,94vw)">
  <template v-if="selected"><h3>{{selected.subject}}</h3><p>我方邮箱：{{selected.account_email}}</p><p>联系人：{{selected.recipients||selected.sender}}</p>
   <template v-if="data.metric==='replies'">
    <p>邮件类型：{{selected.message_kind||'正在识别'}} · 处理状态：{{selected.status}}</p>
    <p v-if="selected.message_id">Message-ID：{{selected.message_id}}</p>
    <p v-if="selected.inbox_href"><RouterLink :to="selected.inbox_href">打开此邮箱的原邮件</RouterLink></p>
    <h4>收到的邮件原文</h4><p v-if="detailLoading">正在读取原邮件，请稍候…</p>
    <el-alert v-if="selected.body_error" :title="selected.body_error" type="warning" :closable="false"/>
    <pre>{{selected.question||(detailLoading?'正在读取…':selected.body_error?'原文暂未取回，请打开邮箱查看或重新点击详情重试。':'邮件未提供可显示的正文。')}}</pre>
    <small v-if="selected.body_source">来源：{{selected.body_source}}</small>
    <h4>我方自动回复</h4><pre>{{selected.reply_body||(selected.status==='ignored'?'该邮件已忽略，系统未向对方发送回复。':'尚未生成或发送回复。')}}</pre>
    <el-alert v-if="selected.status==='uncertain'" title="投递结果待核对，请勿因查看邮件而重复发送。" type="warning" :closable="false"/>
   </template>
   <template v-else><h4>发送正文</h4><pre>{{selected.body}}</pre><p>计划时间：{{selected.scheduled_at}} UTC</p><p>服务器接收时间：{{selected.sent_at||'尚无'}} UTC</p><p v-if="selected.delivery_stage==='unknown'">投递结果待核对，不能当成确定失败。</p></template>
   <p v-if="selected.error_message">{{selected.error_message}}</p>
  </template>
 </el-dialog>
</template>
<style scoped>
.overview-total{display:inline-block;margin-left:12px;color:#3556e8}.overview-search{display:flex;gap:12px;margin-top:18px;max-width:680px}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto}h4{margin-top:20px}
</style>
