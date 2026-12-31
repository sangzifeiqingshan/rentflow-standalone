<script setup lang="ts">
import {endpoint} from './api'
import {californiaTime} from './time'
import RentalApplication from './RentalApplication.vue'
import RentalProgress from './RentalProgress.vue'
import ReplyPipeline from './ReplyPipeline.vue'
import {watch,nextTick,computed,ref} from 'vue'
import {useRoute} from 'vue-router'
const props=defineProps<{data:any}>(),route=useRoute()
watch([()=>props.data.id,()=>route.hash],async()=>{await nextTick();if(route.hash)document.getElementById(route.hash.slice(1))?.scrollIntoView()},{immediate:true})
const selectedBoard=ref('')
const boards=computed(()=>props.data.boards||[])
const boardKey=(b:any)=>b.progress.conversation_key
const activeBoard=computed(()=>boards.value.find((b:any)=>boardKey(b)===selectedBoard.value)||boards.value[0])
watch(()=>props.data.id,()=>{selectedBoard.value=''}, {immediate:true})
watch(activeBoard,board=>{if(board)selectedBoard.value=boardKey(board)},{immediate:true})
const emit=defineEmits<{action:[path:string,values?:Record<string,string>]}>()
const stateNames:Record<string,string>={pending:'等待后台识别',processing:'正在识别',done:'已完成识别',partial:'部分链接未读完，将自动重试',failed:'识别未完成，将自动重试',not_scanned:'尚未识别'}
</script>
<template>
 <p><RouterLink to="/inbox/follow-up">← 返回收件箱</RouterLink> · <a href="#original">本封原文与附件</a> · <a href="#contact-progress">联系人进度与往来</a></p>
 <article class="panel"><h2>{{data.subject}}</h2><p>我方邮箱：{{data.account_email}} · 对应公司：{{data.company_name||'未绑定'}}</p><p>联系人：{{data.sender}}</p><p>{{data.review_label}} · {{data.processing_label}}<template v-if="data.business_category_label"> · 业务分类：{{data.business_category_label}}</template></p><p v-if="data.business_category_reason">{{data.business_category_reason}}</p><p v-if="data.next_retry_at">计划处理：{{data.next_retry_at}} UTC</p><p v-if="data.status==='uncertain'">回复曾进入提交阶段，尚缺最终投递凭据；下方保留提交内容，避免重复投递。</p><details><summary>邮件标识及原处理信息</summary><p>{{data.message_id}}</p><p>{{data.error_message}}</p></details></article>
 <section v-if="data.history_memory" class="panel"><h3>本轮历史知识使用记录</h3><p>环境：{{data.history_memory.environment==='test'?'隔离测试':'正式'}} · 公司编号：{{data.history_memory.company_id||'未绑定，未复用'}} · 联系人：{{data.history_memory.contact}}</p><p>实际沿用的房源证据编号：{{data.history_memory.references?.join('、')||'无'}}；检索到公司 / 规则问答 {{data.history_memory.qa_retrieved?.length||0}} 条，补充进回复 {{data.history_memory.qa_used?.length||0}} 条。</p><p>历史回复原文不直接作为标准答案；当前来信、当前公司资料和当前租赁规则优先。</p><RouterLink to="/reply-memory">查看历史回复知识库与来源 →</RouterLink></section>
 <ReplyPipeline v-if="data.reply_pipeline" :data="data.reply_pipeline" :cases="data.cases"/>
 <section id="contact-progress" class="contact-flow">
  <div class="panel"><h2>联系人流程看板</h2><p>点击流程节点查看分支、当前路径及原话依据。按同一联系人、同一我方邮箱保存；多处办公室可切换查看。</p>
   <el-select v-if="boards.length>1" v-model="selectedBoard" placeholder="选择办公室看板" aria-label="选择办公室看板"><el-option v-for="(board,i) in boards" :key="boardKey(board)" :value="boardKey(board)" :label="(board.progress.property_id||'办公室待确认')+' · '+(Number(i)+1)"/></el-select>
  </div>
  <RentalProgress v-if="activeBoard" :key="boardKey(activeBoard)" :data="activeBoard" :events="activeBoard.events||[]"/>
  <details v-if="data.cases?.length" class="panel"><summary>完整租赁条件表</summary><RentalApplication :cases="data.cases" :selected-key="activeBoard?.progress.conversation_key" @select="selectedBoard=$event"/></details>
 </section>
 <article class="panel" id="original"><h2>本封邮件原文</h2><p v-if="data.body_error">{{data.body_error}}</p><pre>{{data.question||'暂无已保存正文，可重新识别以从对应邮箱定位。'}}</pre><p>来源：{{data.body_source}}</p><h3>{{data.status==='replied'?'我方已提交回复':'已保存的回复内容（以处理状态为准）'}}</h3><pre>{{data.reply_body||'暂无回复内容'}}</pre></article>
 <article class="panel"><h2>本封附件与链接资料</h2><p>{{stateNames[data.resources?.status]||'尚未识别'}} · 附件和网页是待核对的资料，不代表当前仍可租。</p><el-button @click="emit('action','/inbox/replies/'+data.id+'/resources',{})">后台读取原文及识别PDF/房源链接</el-button><p v-if="data.resources?.error">{{data.resources.error}}</p>
  <ul><li v-for="file in data.resources?.files||[]" :key="file.kind+file.id"><a :href="endpoint(`/inbox/replies/${data.id}/files/${file.kind}/${file.id}`)">{{file.filename}}</a> · {{file.bytes||0}} 字节</li></ul>
  <details v-for="(source,i) in data.resources?.sources||[]" :key="i"><summary>{{source.label}} · 查看识别文字</summary><pre>{{source.text}}</pre></details>
  <ul><li v-for="link in data.resources?.links||[]" :key="link.url"><a :href="link.url" target="_blank" rel="noopener noreferrer">{{link.url}}</a> · {{link.status==='read'?'已读取':'暂未读取'}} {{link.error||''}}</li></ul>
  <details v-if="data.resources?.source_links?.length"><summary>邮件中的全部已提取链接</summary><ul><li v-for="link in data.resources.source_links" :key="link"><a :href="link" target="_blank" rel="noopener noreferrer">{{link}}</a></li></ul></details>
  <p v-for="warning in data.resources?.warnings||[]" :key="warning" class="resource-warning">{{warning}}</p>
 </article>
 <article class="panel"><h2>电话跟进与邮件往来</h2><p v-if="!data.calls?.length">暂无电话请求</p><p v-for="call in data.calls||[]" :key="call.id"><RouterLink to="/call-requests?status=all">电话事项 #{{call.id}}</RouterLink> · {{call.status}} · {{call.assignee||'待分配业务员'}}</p>
  <h3>同一联系人与我方邮箱的邮件往来</h3><article v-for="mail in data.history||[]" :key="mail.id"><p><RouterLink :to="'/inbox/replies/'+mail.id">#{{mail.id}} {{mail.subject}}</RouterLink> · {{californiaTime(mail.received_at)}} 加州时间 · {{mail.status}}</p><details><summary>往来正文</summary><pre>{{mail.question||'正文请进入该封详情读取'}}</pre><h4>已保存的回复内容</h4><pre>{{mail.reply_body||'暂无'}}</pre></details></article>
 </article>
</template>
<style scoped>pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:65vh;overflow:auto}[id]{scroll-margin-top:90px}summary{cursor:pointer;padding:10px 0}.resource-warning{color:#9b5800}a{overflow-wrap:anywhere}</style>
