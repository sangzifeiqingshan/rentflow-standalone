<script setup lang="ts">
import {computed,ref} from 'vue'
import DataTable from './DataTable.vue'
import {californiaTime} from './time'
const props=defineProps<{data:any}>()
defineEmits<{action:[path:string,values:Record<string,any>,confirm:string]}>()
const o=computed(()=>props.data.overview||{})
const thread=ref<any>(null)
function openThread(row:any){thread.value=row}
const submitted=computed(()=>Number(o.value.today?.find((c:any)=>c.key==='day_submitted')?.count||0))
const progress=computed(()=>o.value.daily_limit?Math.min(100,submitted.value/Number(o.value.daily_limit)*100):0)
const todayCards=computed(()=>(o.value.today||[]).filter((c:any)=>!['day_pending','day_retry'].includes(c.key)))
const backlogCards=computed(()=>(o.value.today||[]).filter((c:any)=>['day_pending','day_retry'].includes(c.key)))
const number=(v:any)=>Number(v||0).toLocaleString()
const totals:Record<string,[string,string]>={pending:['累计排队收件邮箱','位 · 去重'],contacted:['累计已联系邮箱','位 · 去重'],records:['跨日任务总量','个 · 不含已取消'],sent:['累计提交服务器','封'],failed:['累计明确失败','封'],replies:['累计全部来信','封 · 含通知和退信']}
const recentColumns=[{key:'contact_name',label:'联系人'},{key:'subject',label:'主题'},{key:'message_count',label:'来信数'},{key:'preview',label:'来信摘要'},{key:'processing_label',label:'系统处理进度'},{key:'next_retry_at',label:'继续处理时间（UTC）'}]
</script>
<template>
 <div class="dashboard-overview">
  <section class="panel runtime-panel" aria-label="自动化运行状态">
   <div class="status-line"><div><span class="section-kicker">自动化运行状态</span><h2>主动联系 <el-tag :type="!data.scheduled_enabled?'info':o.send_state==='异常自动暂停'?'danger':o.within_hours?'success':'warning'">{{o.send_state}}</el-tag> <span class="reply-status">自动回复 <el-tag :type="!data.auto_reply_enabled?'info':o.within_hours?'success':'warning'">{{o.reply_state}}</el-tag></span></h2></div>
    <div class="switches"><el-button :disabled="data.busy" @click="$emit('action','/scheduled-inquiries/toggle',{enabled:data.scheduled_enabled?'0':'1'},'确认更改定时发送开关？开启后后台可能创建发送任务。')">{{data.scheduled_enabled?'暂停':'开启'}}定时发送</el-button><el-button @click="$emit('action','/auto-reply/toggle',{enabled:data.auto_reply_enabled?'0':'1'},'确认更改自动回复开关？')">{{data.auto_reply_enabled?'暂停':'开启'}}自动回复</el-button></div>
   </div>
   <div class="clock-line"><span><b>加州</b> {{o.california_now}}</span><span><b>北京时间</b> {{o.china_now}}</span><span>{{o.within_hours?'当前处于工作时段':'下次工作时段：'+o.next_window}}</span></div>
   <div class="runtime-notes"><span>固定加州周一至周五 08:00–18:00，自动处理夏令时</span><RouterLink to="/rental-ops">调度心跳：{{o.heartbeat_fresh?'近期有记录':'未观察到近期记录'}}{{o.heartbeat_at?' · '+o.heartbeat_at+' UTC':''}}</RouterLink><span>最近收信：{{o.latest_received_at?californiaTime(o.latest_received_at)+' 加州时间':'暂无记录'}}</span></div>
   <p v-if="!o.heartbeat_fresh" class="notice">开关表示已启用的配置；近期未观察到调度心跳，请查看运行状态确认后台是否正常执行。</p>
   <p v-if="data.launch_campaign?.pause_reason" class="notice danger">活动暂停原因：{{data.launch_campaign.pause_reason}} · <RouterLink to="/operation-logs?category=system">查看暂停日志 →</RouterLink></p>
  </section>

  <section class="panel today-panel" aria-label="今日邮件进度">
   <div class="section-title"><div><h2>今日主动联系 <span class="date-chip">加州 {{o.local_day}}</span></h2><p>每天同一收件邮箱最多一封主动联系；正常协商回复另计。</p></div><RouterLink to="/operation-logs?category=sending">发送日志 →</RouterLink></div>
   <div class="progress-summary"><strong>{{number(submitted)}} <small>/ {{number(o.daily_limit)}} 封</small></strong><span>已提交邮件服务器</span><span v-if="o.daily_limit_enabled" class="muted">每个发件账号每天最多 {{o.per_account_limit}} 封</span><el-tag v-else type="warning">每日额度限制未启用</el-tag></div>
   <el-progress :percentage="progress" :show-text="false" :stroke-width="9"/>
   <div class="metric-row"><RouterLink v-for="card in todayCards" :key="card.key" :to="card.href" :title="card.description" class="mini-metric"><span>{{card.label}} ↗</span><strong :class="{green:card.key==='day_submitted',amber:card.key==='day_uncertain'}">{{number(card.count)}}<small>{{card.unit}}</small></strong></RouterLink></div>
   <p class="hint">跨日排队任务放在下方累计统计，不作为今天承诺的发送量。已提交不代表送达或已读。</p>
   <div class="reply-strip"><span class="reply-strip-title">正常自动回复</span><RouterLink v-for="card in o.replies||[]" :key="card.key" :to="card.href" :title="card.description">{{card.label}} <b>{{number(card.count)}}</b> {{card.unit}} ↗</RouterLink><span>工作时段内尽快处理，时段外等下个工作日。</span></div>
  </section>

  <section aria-label="租赁业务进展"><div class="section-title"><div><h2>租赁业务进展 <span class="date-chip">累计 / 当前状态</span></h2><p>先看可以继续推进的信息；报价和条件确认不等于已租成。</p></div><RouterLink to="/rental-work">自动租赁工作台 →</RouterLink></div>
   <div class="business-grid"><RouterLink v-for="card in o.business||[]" :key="card.key" :to="card.href" :title="card.description" class="business-card"><span>{{card.label}} <span aria-hidden="true">↗</span></span><strong :class="{green:card.key==='leased_offices'}">{{number(card.count)}}<small>{{card.unit}}</small></strong><small>{{({business_mail:'有正文或房源线索，尚待核实条件',negotiating:'对方邮箱去重，未结束的租赁档案',calls_open:'待分配及已分配，尚未完成',applications_open:'申请准备、合同及交付阶段',leased_offices:'已有真实租赁结果记录'} as Record<string,string>)[card.key]}}</small></RouterLink></div>
  </section>

  <section class="panel attention-panel" aria-label="需要关注的异常"><div class="section-title"><div><h2>需要关注</h2><p>退信单独归档；投递不确定的邮件保留原记录，禁止重复发送。</p></div><RouterLink to="/rental-ops">运行与恢复 →</RouterLink></div><div class="attention-grid"><RouterLink v-for="card in o.issues||[]" :key="card.key" :to="card.href" :title="card.description" :class="{warning:card.count>0&&card.key!=='bounce_notices'}"><span>{{card.label}} ↗</span><strong>{{number(card.count)}} <small>{{card.unit}}</small></strong></RouterLink></div></section>

  <section aria-label="最近业务来信"><div class="section-title"><div><h2>最近业务来信与处理动态</h2><p>仅展示可跟进来信；同一联系人的多封来信合并为一行，点详情可查看原文、附件和联系人流程节点。</p></div><RouterLink to="/overview/business_mail">全部可跟进来信 →</RouterLink></div><DataTable :rows="o.recent||[]" :columns="recentColumns"><template #actions="{row}"><RouterLink :to="row.detail_href">查看详情与看板</RouterLink><el-button v-if="(row.messages?.length||0)>1" text type="primary" @click="openThread(row)">全部 {{row.messages.length}} 封</el-button></template></DataTable></section>
  <el-dialog :model-value="!!thread" @close="thread=null" :title="thread?('该联系人共 '+thread.messages.length+' 封来信'):''" width="min(850px,94vw)">
   <template v-if="thread">
    <p>联系人：{{thread.sender}} · 我方邮箱：{{thread.account_email}}</p>
    <p class="muted">列表行展示最近一封（#{{thread.id}}）的处理进度；下方按从新到旧列出该联系人的全部来信，点击编号可打开单封详情与原回复。</p>
    <article v-for="mail in thread.messages" :key="mail.id" class="thread-mail">
     <h4><RouterLink :to="'/inbox/replies/'+mail.id">#{{mail.id}} {{mail.subject||'（无主题）'}}</RouterLink></h4>
     <p>{{mail.received_at?californiaTime(mail.received_at):'—'}} 加州时间 · {{mail.review_label}}<template v-if="mail.business_category_label"> · {{mail.business_category_label}}</template> · {{mail.processing_label}}</p>
     <p v-if="mail.preview" class="muted">{{mail.preview}}</p>
    </article>
   </template>
  </el-dialog>

  <details class="panel cumulative-panel"><summary>累计统计与跨日任务 <span>历史总量及全部队列，点击展开</span></summary><p class="hint">以下为跨日队列及历史总量，不是今天的发送目标。到期积压会继续受每日总额、账号额度和收件人去重限制。</p><div class="backlog-row"><RouterLink v-for="card in backlogCards" :key="card.key" :to="card.href" :title="card.description">{{card.label}}（含积压） <b>{{number(card.count)}}</b> 个任务 ↗</RouterLink></div><div class="cumulative-grid"><RouterLink v-for="card in data.overview_cards||[]" :key="card.key" :to="card.href" :title="card.description"><span>{{totals[card.key]?.[0]||card.label}} ↗</span><strong>{{number(card.count)}}</strong><small>{{totals[card.key]?.[1]}}</small></RouterLink></div><div v-if="data.launch_campaign" class="campaign-summary"><b>交叉发送活动 · 跨日累计额度</b><p>计划起始日 {{data.launch_campaign.local_date}} · 总额度 {{number(data.launch_campaign.max_openings)}} · 当前待发 {{number(data.launch_campaign.queued)}} · 已提交 {{number(data.launch_campaign.sent)}} · 明确失败 {{number(data.launch_campaign.failed)}} · 待核对 {{number(data.launch_campaign.unknown)}}</p><span>跨日活动总量与今日额度分别统计。<RouterLink to="/overview/records">查看全部任务 →</RouterLink></span></div></details>
  <p class="data-stamp">页面数据更新于 {{o.generated_at}} UTC · 每 10 秒自动刷新 · 本页展示本地已保存记录，不在打开页面时连接邮箱。</p>
 </div>
</template>
<style scoped>
.dashboard-overview{display:grid;grid-template-columns:minmax(0,1fr);gap:24px;min-width:0}
.dashboard-overview>*{min-width:0}
.dashboard-overview .panel{margin:0;padding:24px}
.dashboard-overview h2{margin:0;font-size:19px;line-height:1.6}
.thread-mail{border-top:1px solid #eef1f6;padding:12px 0}
.thread-mail h4{margin:0 0 6px}
.muted{color:#65758d}
.dashboard-overview small{display:inline}
.section-title,.status-line{display:flex;justify-content:space-between;align-items:center;gap:18px;flex-wrap:wrap}
.section-title{margin-bottom:16px}
.section-title p{margin:4px 0 0;font-size:13px;color:#6e7e98}
.section-title>a{font-size:13px}
.status-line>div:first-child{min-width:0}
.switches{display:flex;flex-wrap:wrap;gap:8px;flex-shrink:0}
.switches .el-button+.el-button{margin-left:0}
.section-kicker{font-size:12px;color:#71819a}
.reply-status{margin-left:24px}
.clock-line{display:flex;gap:26px;flex-wrap:wrap;padding:18px 0 12px;font-size:14px}
.clock-line b{margin-right:8px}
.runtime-notes{display:flex;flex-wrap:wrap;gap:8px 24px;font-size:12px;color:#6e7e98}
.notice{font-size:13px;background:#fff7e6;color:#8a5700;border-radius:7px;padding:10px 12px;margin:12px 0 0}
.danger{background:#fff0ef;color:#b93434}
.date-chip{display:inline-block;font-size:12px;font-weight:400;background:#eef2ff;color:#586e9a;border-radius:5px;padding:3px 8px;vertical-align:middle;margin-left:8px}
.progress-summary{display:flex;align-items:baseline;flex-wrap:wrap;gap:12px;margin:12px 0}
.progress-summary>strong{font-size:36px;color:#172d50;white-space:nowrap}
.progress-summary small{font-size:18px;font-weight:400;color:#8290a9}
.progress-summary>span{font-size:13px}
.muted,.hint{color:#7a89a2}
.metric-row{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));margin:22px 0 12px}
.mini-metric{display:grid;gap:8px;padding:0 20px;border-right:1px solid #e8edf5;color:#263d61;min-width:0}
.mini-metric:first-child{padding-left:0}
.mini-metric:last-child{border:0}
.mini-metric>span{font-size:13px}
.mini-metric strong{font-size:27px;white-space:nowrap}
.mini-metric small,.business-card strong small{font-size:12px;font-weight:400;color:#8a98b1;margin-left:6px}
.hint{font-size:12px;margin:12px 0}
.reply-strip{display:flex;align-items:center;flex-wrap:wrap;gap:12px 24px;border-top:1px solid #e8edf5;padding-top:16px;font-size:13px}
.reply-strip>span:last-child{font-size:12px;color:#8290a9}
.reply-strip b{font-size:18px;margin-left:5px}
.reply-strip-title{font-weight:600}
.business-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:16px}
.business-card{display:flex;flex-direction:column;gap:14px;background:#fff;border:1px solid #e0e7f3;border-radius:12px;padding:22px;color:#233a5d;transition:border-color .15s;min-width:0}
.business-card:hover,.attention-grid>a:hover{border-color:#4864ef}
.business-card>span{font-size:14px;font-weight:600;display:flex;justify-content:space-between;gap:6px}
.business-card>span>span{color:#8d9fbd}
.business-card>strong{font-size:32px;white-space:nowrap}
.business-card>small{font-size:12px;color:#8090ab;line-height:1.7}
.green{color:#009a83!important}
.amber{color:#be7a16!important}
.attention-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.attention-grid>a{border:1px solid #e7ecf5;border-radius:8px;padding:14px 16px;display:flex;justify-content:space-between;align-items:baseline;gap:10px;color:#4b5f7d;font-size:13px;min-width:0}
.attention-grid strong{font-size:21px;white-space:nowrap}
.attention-grid small{font-size:11px;font-weight:400}
.attention-grid .warning{color:#ad6713;background:#fffaf2;border-color:#f2dfbd}
.backlog-row{display:flex;flex-wrap:wrap;gap:12px 24px;font-size:13px;padding:12px 0}
.cumulative-panel summary{cursor:pointer;font-weight:600;font-size:15px}
.cumulative-panel summary>span{font-size:12px;font-weight:400;color:#8190a7;margin-left:10px}
.cumulative-grid{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:18px;margin-top:24px}
.cumulative-grid>a{display:grid;gap:8px;font-size:12px;color:#687d9d;min-width:0}
.cumulative-grid strong{font-size:24px;color:#2e4363;white-space:nowrap}
.campaign-summary{border-top:1px solid #e7ecf5;margin-top:24px;padding-top:18px;font-size:13px;color:#6e7e98}
.data-stamp{font-size:12px;color:#8b99ad;text-align:right;margin:0}
.dashboard-overview a:focus-visible{outline:3px solid #96a8ff;outline-offset:3px}
.dashboard-overview :deep(.table-wrap){min-width:0;max-width:100%}
.dashboard-overview :deep(.el-table){max-width:100%}
@media(max-width:1200px){.business-grid{grid-template-columns:repeat(3,minmax(0,1fr))}.attention-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.cumulative-grid{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:760px){.metric-row{grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}.mini-metric{border:0;padding:0}.business-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.reply-status{display:block;margin-left:0}.attention-grid{grid-template-columns:1fr}.cumulative-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.dashboard-overview .panel{padding:18px}.business-card{padding:18px}.progress-summary>strong{font-size:30px}}
</style>
