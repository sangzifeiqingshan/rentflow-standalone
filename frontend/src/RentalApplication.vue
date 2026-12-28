<script setup lang="ts">
import {computed,ref,watch} from 'vue'
const props=defineProps<{cases:any[],selectedKey?:string}>()
const emit=defineEmits<{select:[key:string]}>()
const selected=ref<number|null>(null)
watch(()=>props.cases.map(c=>c.id).join(',')+'|'+(props.selectedKey||''),()=>{
 const linked=props.cases.find(c=>c.conversation_key===props.selectedKey)
 if(linked)selected.value=linked.id
 else if(props.cases.length===1)selected.value=props.cases[0].id
 else if(!props.cases.some(c=>c.id===selected.value))selected.value=null
},{immediate:true})
const current=computed(()=>props.cases.find(c=>c.id===selected.value))
const labels:Record<string,string>={waiting_options:'等待替代办公室',collecting:'自动沟通中',ready_for_application:'条件已确认 · 待推进申请',review_required:'存在例外 · 继续协商',application_in_progress:'申请处理中',not_suitable:'不符合硬条件',withdrawn:'已停止联系'}
const count=computed(()=>current.value?.requirements.filter((r:any)=>r.confirmed).length||0)
const problematic=(r:any)=>r.conflict||(r.confirmed&&(r.field==='shared_office'?r.value===true:r.value===false))
</script>
<template>
 <section class="panel rental-application">
  <div class="application-heading"><div><h2>自动租赁沟通与申请</h2><p>独立办公环境 · 月租预算 ≤ USD 5,000 · 租期不限 · 转租或 B 公司承租、A 公司担保</p></div><RouterLink to="/rental-work?view=applications">查看申请与办理</RouterLink></div>
  <el-alert title="以租到合适办公室为目标自动回复和协商。需要室内、室外实况；公司名只拍室外，可与室外实况合并。拍摄及代收信服务在预设50～100美元范围内自动协商；实际支付按已配置接口和回执处理。" type="info" :closable="false" show-icon/>
  <el-select v-if="cases.length>1" v-model="selected" @change="emit('select',cases.find(c=>c.id===selected)?.conversation_key||'')" placeholder="选择本联系人的租赁案件" aria-label="租赁条件案件"><el-option v-for="c in cases" :key="c.id" :value="c.id" :label="c.property_id+' · '+labels[c.status]"/></el-select>
  <template v-if="current">
   <div class="application-status"><el-tag :type="current.status==='not_suitable'?'danger':current.status==='review_required'?'warning':'primary'">{{current.automation?.phase_label||labels[current.status]||current.status}}</el-tag><span>房源 {{current.property_id}} · 已记录 {{count}} 项 · {{current.updated_at}} UTC</span></div>
   <p v-if="current.assigned_to&&!current.automation?.active">申请负责人：<b>{{current.assigned_to}}</b> · 接手时间 {{current.claimed_at}} UTC</p>
   <p v-if="current.operator_note">处理备注：{{current.operator_note}}</p>
   <el-alert v-for="reason in current.review_reasons" :key="reason" :title="reason" type="warning" :closable="false"/>
   <el-alert v-if="current.negotiating?.length" :title="'正在自动协商有偿提供：'+current.negotiating.join('、')" type="info" :closable="false" show-icon/>
   <p v-if="current.missing_labels.length"><b>待确认：</b>{{current.missing_labels.join('、')}}</p>
   <p v-else-if="current.status==='ready_for_application'"><b>条件已问清，按预设条件继续准备申请。</b></p>
   <p v-if="current.handoff_delivery==='pending'&&!current.automation?.active">最后一封确认邮件尚待提交；此处不表示对方已收到通知。</p>
   <p v-for="(condition,key) in current.conditions||{}" :key="String(key)"><b>有前置条件，尚未核实：</b>{{condition.evidence}}</p>
   <p v-if="current.validation_issues?.length"><b>有信息需要澄清，本轮未把不明确的信息记为确认。</b></p>
   <el-table :data="current.requirements" row-key="field" class="requirements-table">
    <el-table-column prop="label" label="确认事项" min-width="180"/>
    <el-table-column label="已确认条件 / 报价" min-width="200"><template #default="{row}"><span :class="{'condition-warning':problematic(row)}">{{row.field==='lease_term'&&!row.confirmed?'我方租期不限，可按对方提供的租期办理':row.display}}</span><el-tag v-if="row.conflict" type="danger" size="small">前后矛盾，需澄清</el-tag></template></el-table-column>
    <el-table-column label="依据" min-width="160"><template #default="{row}"><details v-if="row.evidence"><summary>查看对方原话</summary><pre>{{row.evidence}}</pre></details><span v-else>尚无明确依据</span></template></el-table-column>
   </el-table>
   <div v-if="current.next_questions.length" class="next-questions"><b>下一步需询问</b><p v-for="q in current.next_questions" :key="q">{{q}}</p></div>
  </template>
  <el-empty v-else description="请选择案件查看租赁条件"/>
 </section>
</template>
<style scoped>
.application-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}.application-heading h2{margin-bottom:8px}.application-heading p{color:#64748b;line-height:1.7}.application-status{display:flex;gap:12px;flex-wrap:wrap;align-items:center;margin:20px 0 12px}.application-status span{font-size:13px}.condition-warning{color:#b45309}.next-questions{margin-top:18px;padding:16px;background:#f8fafc;border-radius:10px}.next-questions p{line-height:1.6}.rental-application .el-select{margin-top:16px;min-width:280px}.rental-application pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}.requirements-table{margin-top:16px}
</style>
