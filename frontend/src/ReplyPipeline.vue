<script setup lang="ts">
const props=defineProps<{data:any,cases?:any[]}>()
const certainty:Record<string,string>={confirmed:'已明确陈述（未独立核验）',unconfirmed:'待确认',contradictory:'存在矛盾'}
const intent:Record<string,string>={question:'对方提问',information:'信息说明',negation:'否定条件',conditional_promise:'附条件承诺',quote_change:'报价变化',property_relation:'房源对应',phone_request:'电话请求',viewing:'看房',application:'申请',wait:'等待',courtesy:'礼貌回复',stop_contact:'停止联系',human_request:'接管请求'}
const label=(field:string)=>props.cases?.flatMap((c:any)=>c.requirements||[]).find((r:any)=>r.field===field)?.label||field
const purposes:Record<string,string>={clarify:'澄清条件',confirm:'确认条件',negotiate:'协商替代方案或费用',request_alternative_office:'询问替代办公室',request_application_form_and_draft_lease:'索取申请表及租约草案',clarify_exact_conflicting_or_missing_office_detail:'澄清矛盾或房源关系'}
const asks=(data:any,id:string)=>(data.decision?.asks||[]).filter((a:any)=>a.office===id).map((a:any)=>a.field?label(a.field):purposes[a.purpose]||'确认下一步办理事项').join('、')||'无'
</script>
<template>
 <section class="panel" aria-label="回复四层处理记录"><h2>本轮回复处理记录</h2>
  <p>{{data.status==='approved'?'审核通过（实际投递以邮件处理状态为准）':data.status==='suppressed'?'已停止回复':'审核未通过，已阻止发送'}} · 公司、联系人和各房源独立取证。</p>
  <div class="stages"><span>① 理解：{{data.understanding?.intents?.length||0}} 类意图 / {{data.understanding?.questions?.length||0}} 个问题</span><span>② 决策：{{data.decision?.offices?.length||0}} 处房源</span><span>③ 生成：{{data.audit?.attempts?.length||0}} 次</span><span>④ 审核：{{data.approved?'通过':'阻止发送'}}</span></div>
  <details><summary>理解：问题、条件与原文证据</summary>
   <article v-for="(item,i) in data.understanding?.intents||[]" :key="'i'+i"><strong>{{intent[item.type]||item.type}}</strong> · {{certainty[item.certainty]||item.certainty}} · {{item.property_ref||'会话事项'}}<blockquote>{{item.evidence?.quote}}</blockquote></article>
   <h3>本轮需要回答的问题</h3><p v-for="q in data.understanding?.questions||[]" :key="q.id">{{q.text}} <small>（{{q.property_ref||'会话事项'}}）</small></p>
   <h3>事实与承诺</h3><article v-for="(o,i) in data.understanding?.observations||[]" :key="'o'+i"><p>{{o.property_ref||'待明确房源'}} · {{o.field?label(o.field):intent[o.kind]}} · {{certainty[o.certainty]}}</p><blockquote>{{o.evidence?.quote}}</blockquote><p v-if="o.condition">前提条件：{{o.condition}}</p></article>
  </details>
  <details><summary>决策：还缺什么、下一步如何处理</summary><article v-for="o in data.decision?.offices||[]" :key="o.id"><h3>{{o.reference||'房源待确认'}}</h3><p>下一步：{{o.next_step}}</p><p>尚缺条件：{{o.missing_fields?.map(label).join('、')||'无'}}</p><p>本轮追问：{{asks(data,o.id)}}</p></article><p>付款、签约、修改业务条件：模型均无权执行。</p></details>
  <details><summary>上下文：允许使用的事实与来源</summary><article v-for="(fact,key) in data.decision?.ledger||{}" :key="key"><p><strong>{{key}}</strong> · {{certainty[fact.certainty]||fact.certainty}} · {{fact.freshness==='historical_report'?'历史报告，不能当成新报价':fact.freshness==='current_report'?'本轮报告':'当前授权资料或规则'}}</p><pre>{{typeof fact.value==='object'?JSON.stringify(fact.value,null,2):fact.value}}</pre><blockquote v-for="(e,i) in fact.evidence||[]" :key="i">{{e.quote||e.source}}<small v-if="e.message_key"> · 来源邮件 {{e.message_key}}</small></blockquote></article></details>
  <details><summary>审核：修正次数与未通过事项</summary><p v-if="data.audit?.reason">{{data.audit.reason}}</p><article v-for="a in data.audit?.attempts||[]" :key="a.attempt"><h3>第 {{a.attempt}} 次生成</h3><p>规则检查：{{a.deterministic_errors?.length?a.deterministic_errors.join('、'):'通过'}}</p><p>语义审核：{{a.semantic_review?.approved?'通过':'未通过'}}</p><p v-for="(issue,i) in a.semantic_review?.issues||[]" :key="i">{{issue.code}}：{{issue.detail}}</p></article><p>审核凭据：{{data.audit_id}}</p></details>
 </section>
</template>
<style scoped>.stages{display:flex;flex-wrap:wrap;gap:12px;padding:12px 0}.stages span{background:#f1f4ff;padding:10px;border-radius:8px}summary{cursor:pointer;padding:12px 0}article{border-top:1px solid #e8edf6;padding:8px 0}blockquote{border-left:3px solid #b8c5ff;margin:8px 0;padding:8px 14px;white-space:pre-wrap}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:240px;overflow:auto}small{color:#60708c}</style>
