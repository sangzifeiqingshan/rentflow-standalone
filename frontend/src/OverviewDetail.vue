<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useRouter} from 'vue-router'
import DataTable from './DataTable.vue'
import PagePager from './PagePager.vue'
const props=defineProps<{data:any}>(),router=useRouter(),query=ref(''),selected=ref<any>(null)
watch(()=>props.data.query,v=>query.value=v||'',{immediate:true})
watch(()=>props.data.metric,()=>selected.value=null)
const contact=computed(()=>['pending','contacted'].includes(props.data.metric))
const columns=computed(()=>{
 const fields=contact.value?'email:联系邮箱,names:姓名,companies:公司,label:备注,timezone:时区,sent_count:成功发信数,last_sent_at:最近发信（UTC）':props.data.metric==='replies'?'id:ID,sender:联系人,account_email:我方邮箱,subject:主题,status:处理状态,received_at:收件时间（UTC）':'id:ID,recipients:收件人,account_email:发件邮箱,subject:主题,status:状态,attempts:尝试次数,sent_at:成功时间（UTC）,error_message:说明'
 return fields.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
})
function search(page=1){router.push({path:'/overview/'+props.data.metric,query:{q:query.value||undefined,page}})}
</script>
<template>
 <div class="back-link"><RouterLink to="/">← 返回概览</RouterLink></div>
 <section class="panel"><h2>{{data.label}} <span class="overview-total">{{data.total??0}}</span></h2><p>{{data.definition}}</p>
  <form class="overview-search" @submit.prevent="search()"><el-input v-model="query" placeholder="搜索邮箱、姓名、公司或主题" clearable aria-label="搜索明细"/><el-button native-type="submit" type="primary">查询</el-button></form>
 </section>
 <DataTable :rows="(data.rows||[]).map((r:any)=>({...r,_key:r.email||r.id}))" :columns="columns"><template #actions="{row}">
  <RouterLink v-if="contact" :to="{path:'/rental-contacts',query:{q:row.email}}">联系人资料</RouterLink>
  <el-button v-else text type="primary" @click="selected=row">查看详情</el-button>
 </template></DataTable>
 <PagePager :page="data.page||1" :total="data.total||0" @change="search"/>
 <el-dialog :model-value="!!selected" @close="selected=null" title="邮件详情" width="min(850px,94vw)">
  <template v-if="selected"><h3>{{selected.subject}}</h3><p>我方邮箱：{{selected.account_email}}</p><p>联系人：{{selected.recipients||selected.sender}}</p>
   <template v-if="data.metric==='replies'"><h4>对方来信</h4><pre>{{selected.question||'暂无正文'}}</pre><h4>我方回复</h4><pre>{{selected.reply_body||'尚无回复正文'}}</pre></template>
   <template v-else><h4>发送正文</h4><pre>{{selected.body}}</pre><p>计划时间：{{selected.scheduled_at}} UTC</p><p>服务器接收时间：{{selected.sent_at||'尚无'}} UTC</p><p v-if="selected.delivery_stage==='unknown'">投递结果待核对，不能当成确定失败。</p></template>
   <p v-if="selected.error_message">{{selected.error_message}}</p>
  </template>
 </el-dialog>
</template>
<style scoped>
.overview-total{display:inline-block;margin-left:12px;color:#3556e8}.overview-search{display:flex;gap:12px;margin-top:18px;max-width:680px}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:45vh;overflow:auto}h4{margin-top:20px}
</style>
