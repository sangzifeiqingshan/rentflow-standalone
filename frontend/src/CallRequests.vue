<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useRouter} from 'vue-router'
import {endpoint} from './api'
import {californiaTime} from './time'
import FormPanel from './FormPanel.vue'
const props=defineProps<{data:any}>(),router=useRouter()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const query=ref('')
watch(()=>props.data.query,v=>{query.value=v||''},{immediate:true})
const statuses=[{value:'pending',label:'待分配'},{value:'assigned',label:'已分配'},{value:'done',label:'已跟进'}]
const filteredExport=computed(()=>endpoint('/call-requests/export?'+new URLSearchParams({status:props.data.status||'pending',q:props.data.query||''})))
function search(){router.push({path:'/call-requests',query:{status:props.data.status||'pending',q:query.value.trim()}})}
function fields(item:any){
 const v=item.manual_details||{}
 return [
  {name:'status',label:'状态',value:item.status,options:statuses},
  {name:'assignee',label:'跟进业务员',value:item.assignee},
  {name:'broker_name',label:'补充或更正中介姓名',value:v.broker_name},
  {name:'broker_company',label:'补充或更正中介公司',value:v.broker_company},
  {name:'additional_phone',label:'补充联系电话（需核实）',value:v.additional_phone},
  {name:'property_address',label:'补充房源地址（请勿填写中介办公地址）',value:v.property_address},
  {name:'suite',label:'补充房号 / 套间',value:v.suite},
  {name:'area',label:'补充面积及单位',value:v.area},
  {name:'rent_quote',label:'补充报价、计费周期及另收费用',type:'textarea',value:v.rent_quote},
  {name:'talking_points',label:'补充或更正待沟通事项',type:'textarea',value:v.talking_points},
  {name:'note',label:'沟通结果 / 下次跟进备注',type:'textarea',value:item.note},
 ]
}
</script>
<template>
 <article class="panel">
  <p><RouterLink to="/call-requests">待分配 {{data.counts?.pending||0}}</RouterLink> · <RouterLink to="/call-requests?status=assigned">已分配 {{data.counts?.assigned||0}}</RouterLink> · <RouterLink to="/call-requests?status=done">已跟进 {{data.counts?.done||0}}</RouterLink> · <RouterLink to="/call-requests?status=all">全部事项</RouterLink></p>
  <p>给业务员的通话资料：中介身份、电话、房源及报价线索、待沟通事项和邮件出处。中介办公地址单独列出；房源和费用仍需通话核实。</p>
  <form class="call-search" @submit.prevent="search"><el-input v-model="query" aria-label="搜索电话事项" placeholder="搜索中介姓名、公司、邮箱、电话或房源地址" clearable/><el-button native-type="submit" type="primary">查询</el-button></form>
  <p><a :href="endpoint('/call-requests/export')">导出全部事项 Excel</a> · <a :href="filteredExport">导出当前筛选 Excel</a></p>
  <p class="call-hint">Excel 包含“业务员交接”和“完整资料29列”两张表，直接读取当前数据库；已设置列宽、筛选和冻结表头。</p>
  <p class="call-hint">一处房源或套间一行，同一电话事项可能有多行；缺失项保留为空或标注待提供。系统不自动拨号或承诺通话时间，邮件协商继续。</p>
  <p v-if="data.has_more" class="call-warning">页面显示前500个匹配事项，可缩小搜索范围；导出包含全部匹配事项。</p>
 </article>
 <el-empty v-if="!data.requests?.length" description="暂无对应电话事项"/>
 <article class="panel" v-for="item in data.requests||[]" :key="item.id">
  <div class="call-heading"><h2>#{{item.id}} {{item.broker_name||item.recipient}}</h2><el-tag>{{item.status_label}}</el-tag></div>
  <p>中介公司：{{item.broker_company||'尚未提供'}} · 中介邮箱：{{item.recipient}}</p>
  <p>我方邮箱：{{item.account_email}} · 承租公司：{{item.tenant_company||'尚未绑定'}}</p>
  <p>跟进业务员：{{item.assignee||'待分配'}} · 最近更新：{{item.updated_at}} UTC</p>
  <p v-if="item.note">沟通结果 / 下次跟进：{{item.note}}</p>
  <ul v-if="item.phone_details?.length" class="call-phones"><li v-for="phone in item.phone_details" :key="phone.number"><b>{{phone.number}}</b> · {{phone.label}}</li></ul><p v-else>联系电话尚未提供，请补录或核对邮件。</p>
  <p v-if="item.broker_office_address" class="call-hint">中介办公地址（非租赁房源）：{{item.broker_office_address}}</p>
  <p v-for="warning in item.warnings||[]" :key="warning" class="call-warning">{{warning}}</p>
  <h3>房源与报价线索</h3>
  <el-table v-if="item.properties?.length" :data="item.properties" class="call-properties">
   <el-table-column prop="address" label="房源地址 / 项目原记录" min-width="220"/>
   <el-table-column prop="suite" label="房号 / 套间" min-width="110"/>
   <el-table-column prop="area" label="面积" min-width="100"/>
   <el-table-column label="报价与资料出处" min-width="260"><template #default="{row}"><pre>{{row.rent_quote||'报价尚未提供'}}</pre><p>{{row.source}}</p><el-tag type="warning" size="small">{{row.verification}}</el-tag><details v-if="row.evidence"><summary>查看原话依据</summary><pre>{{row.evidence}}</pre></details></template></el-table-column>
  </el-table>
  <p v-else>尚未获得可明确关联的房源。请通话时确认地址、房号、面积及报价后补录。</p>
  <h3>待沟通事项</h3><pre>{{item.talking_points}}</pre>
  <details><summary>查看对方电话请求原文</summary><pre>{{item.request_text}}</pre></details>
  <p v-if="item.reply_id"><RouterLink :to="item.source_href">打开来源邮件、附件及租赁进度 #{{item.reply_id}}</RouterLink><br>{{item.source_subject}} · {{californiaTime(item.source_received_at)}} 加州时间</p>
  <details><summary>分配业务员 / 补全资料 / 记录通话结果</summary><p class="call-hint">补充资料保存在本条电话事项中；姓名和公司留空时继续使用关联资料。人工补充房源单独保留，不覆盖邮件或附件原始信息。</p><FormPanel :key="item.id+':'+item.updated_at+':'+JSON.stringify(item.manual_details)" :fields="fields(item)" submit="保存资料与跟进情况" @submit="emit('submit','/call-requests/'+item.id,$event)"/></details>
 </article>
</template>
<style scoped>
pre{white-space:pre-wrap;overflow-wrap:anywhere;margin:8px 0;max-height:240px;overflow:auto}.call-search{display:flex;gap:12px;max-width:860px}.call-heading{display:flex;align-items:center;justify-content:space-between;gap:16px}.call-hint{color:#66758e;font-size:13px}.call-warning{color:#9b5800}.call-phones{padding-left:20px}.call-phones li{margin:6px 0}.call-properties{margin:12px 0}summary{cursor:pointer;padding:12px 0}
</style>
