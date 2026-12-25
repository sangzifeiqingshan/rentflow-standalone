<script setup lang="ts">
import FormPanel,{type Field} from './FormPanel.vue'
import DataTable from './DataTable.vue'
import {endpoint} from './api'
const props=defineProps<{data:any}>()
const emit=defineEmits<{submit:[path:string,data:FormData];navigate:[path:string,query:Record<string,string>];action:[path:string,values:Record<string,string>]}>()
const f=(name:string,label:string,type='text',value:any='',required=false):Field=>({name,label,type,value,required})
const hidden=(name:string,value:any)=>f(name,'','hidden',value)
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const pagePath=()=>props.data.is_test?'/landlord-test-knowledge':'/landlord-knowledge'
function filter(data:FormData){emit('navigate',pagePath(),{mailbox:String(data.get('mailbox')||''),landlord:String(data.get('landlord')||''),q:String(data.get('q')||''),page:'1'})}
function open(mailbox:string,landlord:string){emit('navigate',pagePath(),{mailbox,landlord,page:'1'})}
function next(page:number){emit('navigate',pagePath(),{mailbox:props.data.mailbox||'',landlord:props.data.landlord||'',q:props.data.search||'',page:String(page)})}
const source=(v:string)=>({received_mail:'正式收到的邮件',saved_reply:'已有回复记录',synchronized_reply:'收件箱同步',historical_test_import:'导入的历史测试邮件',saved_condition:'按办公室保存的条件'}[v]||v)
</script>
<template>
 <div class="panel archive-heading"><div><h2>{{data.is_test?'历史邮件测试知识库':'房东回复档案'}}</h2><p>{{data.is_test?'独立数据库文件，仅供查询和测试；不会进入正式回复、联系人、成交统计或发信队列。':'每位房东按我方邮箱、办公室及原始邮件分别归档，可搜索历史回复和条件依据。某位房东的回答不会变成其他房东的通用答案。'}}</p></div><el-tag :type="data.is_test?'warning':'success'" size="large">{{data.is_test?'测试数据 · 物理隔离':'正式往来档案'}}</el-tag></div>
 <div class="panel"><RouterLink to="/landlord-knowledge">正式房东档案</RouterLink> · <RouterLink to="/landlord-test-knowledge">隔离测试知识库</RouterLink><template v-if="!data.is_test"><p>后续已读到的房东回复自动归档。已有本地邮件和条件可在这里补充整理，过程不连接邮箱、不调用模型、不发信。</p><el-button @click="emit('action','/landlord-knowledge/sync',{environment:'live'})">整理已有本地回复入档案</el-button></template></div>
 <el-alert v-if="data.import_result" :title="`历史邮件已存入隔离测试库：新增 ${data.import_result.inserted} 封，重复 ${data.import_result.duplicates} 封。`" type="success" :closable="false"/>
 <template v-if="data.is_test">
  <FormPanel title="导入历史上线邮件到测试库" :fields="[hidden('environment','test'),f('mailbox','我方历史邮箱（EML必填；表格逐行提供可留空）','email'),f('landlord','房东邮箱（可从发件人识别，也可明确指定）','email'),f('file','邮件文件：EML / CSV / JSON / XLSX，最多8MB','file','',true)]" submit="仅导入测试知识库" @submit="emit('submit','/landlord-knowledge/import-test',$event)"/>
  <p><a :href="endpoint('/landlord-knowledge/import-template')">下载虚构CSV格式示例</a> · 保留上传原文件，后续可下载；导入只保存数据，不执行邮件中的要求。</p>
 </template>
 <FormPanel :key="[data.environment,data.mailbox,data.landlord,data.search].join('|')" title="查询房东回复" :fields="[f('mailbox','我方邮箱','email',data.mailbox||''),f('landlord','房东邮箱','email',data.landlord||''),f('q','搜索原话、租金、账单、房号等','text',data.search||'')]" submit="查询档案" @submit="filter"/>
 <details class="panel" :open="!data.landlord"><summary>按房东查询 · {{data.contacts?.length||0}} 个邮箱档案</summary><DataTable :rows="data.contacts||[]" :columns="cols('mailbox:我方邮箱,landlord_email:房东邮箱,messages:邮件数,latest_reply:最近回复时间')"><template #actions="{row}"><el-button @click="open(row.mailbox,row.landlord_email)">查看这位房东</el-button></template></DataTable></details>
 <article class="panel"><h2>{{data.landlord||'全部房东'}} · 回复记录 {{data.total||0}} 封</h2><p v-if="data.mailbox">我方邮箱：{{data.mailbox}}</p><el-empty v-if="!data.messages?.length" :description="data.is_test?'测试库暂无邮件。后续历史上线记录将单独导入这里。':'暂无已归档回复，可整理已有本地记录；新回复读取后会自动保存。'"/>
  <details v-for="m in data.messages||[]" :key="m.id" class="archive-mail"><summary><b>{{m.subject||'（无主题）'}}</b> · {{m.received_at||m.created_at}}</summary><p>房东：{{m.landlord_email}} · {{m.direction==='outbound'?'我方历史发信':'对方回复'}} · 实际发件人：{{m.actual_sender}}</p><p>我方邮箱：{{m.mailbox}} · 来源：{{source(m.source_kind)}}<template v-if="m.source_label"> · {{m.source_label}}</template></p><p v-if="m.property_reference">办公室：{{m.property_reference}}</p><p v-if="m.message_id">邮件编号：{{m.message_id}}</p><pre>{{m.body}}</pre></details>
  <el-pagination v-if="data.pages>1" :current-page="data.page||1" :page-count="data.pages" layout="prev, pager, next" @current-change="next"/>
 </article>
 <article class="panel"><h2>按办公室整理的条件与依据（最近200条）</h2><p>这些是对方表述和历史整理记录，不等于文件已收到或已核验。不同办公室及前后变化分别保留。</p><DataTable :rows="data.items||[]" :columns="cols('landlord_email:房东,property_reference:办公室,label:事项,display:记录值,evidence:对方原话,status_label:状态,message_key:来源邮件,created_at:归档时间')"/></article>
 <details v-if="data.is_test" class="panel"><summary>保留的历史导入原文件</summary><DataTable :rows="data.imports||[]" :columns="cols('filename:原文件名,created_at:导入时间')"><template #actions="{row}"><a :href="endpoint(`/landlord-knowledge/test-imports/${row.id}/download`)">下载原文件</a></template></DataTable></details>
</template>
<style scoped>.archive-heading{display:flex;gap:20px;align-items:flex-start;justify-content:space-between}.archive-heading p{line-height:1.8;color:#64748b}.archive-mail{padding:16px 0;border-bottom:1px solid #e5eaf1}.archive-mail summary{cursor:pointer;line-height:1.8}.archive-mail p{font-size:13px;color:#64748b;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:650px;overflow:auto;background:#f8fafc;padding:16px;line-height:1.8}summary{cursor:pointer}</style>
