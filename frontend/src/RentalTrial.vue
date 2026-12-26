<script setup lang="ts">
import {computed} from 'vue'
import FormPanel,{type Field} from './FormPanel.vue'
import DataTable from './DataTable.vue'
import {endpoint} from './api'
const props=defineProps<{page:string,data:any}>()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const field=(name:string,label:string,type='text',value:any='',required=false):Field=>({name,label,type,value,required})
const hidden=(name:string,value:any):Field=>field(name,'','hidden',value)
const select=(name:string,label:string,options:any[],value:any=''):Field=>({name,label,options,value})
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const statuses:Record<string,string>={active:'可继续演练',needs_review:'等待人工审核',human:'建议交人工（演练）',stopped:'停止沟通（演练）',closed:'已关闭',pending:'待审核',approved:'审核通过',rejected:'已驳回'}
const modes:Record<string,string>={live:'正常运行',local_review:'本地演练',recovery:'恢复核对'}
const health:Record<string,string>={ok:'已验证',error:'异常',demo:'本地演示',not_used:'当前未使用',not_observed:'尚未观察到',verified:'校验通过',invalid:'校验失败',not_exercised:'尚未演练'}
const checks=computed(()=>(props.data.checks||[]).map((c:any)=>({...c,status_label:health[c.status]||c.status})))
const run=computed(()=>props.data.selected)
const pending=computed(()=>(props.data.turns||[]).find((t:any)=>t.decision==='pending'))
const outcomes=[{value:'simulated_application',label:'模拟提交申请'},{value:'simulated_leased',label:'模拟成交（不计入正式成交）'},{value:'simulated_lost',label:'模拟未成交'},{value:'paused',label:'暂停本地演练'}]
const assessment=[{value:'',label:'未评估'},{value:'yes',label:'是'},{value:'no',label:'否'}]
const sample=JSON.stringify({intent:'business',updates:[],questions:[]},null,2)
</script>
<template>
 <template v-if="page==='rental_ops'">
  <el-alert :title="'当前模式：'+(modes[data.mode]||data.mode)" :type="data.external_automation_enabled?'info':'success'" :closable="false"/>
  <p>本地演练与恢复核对模式下，真实邮件收发、模型和对外通知暂停。数据库、队列连接及心跳单独检查。</p>
  <DataTable :rows="checks" :columns="cols('name:检查项,status_label:结果,detail:说明')"/>
  <article class="panel"><h2>邮件问题队列</h2><p>临时故障先按10秒、20秒、30秒重试；仍失败的邮件每隔30～60分钟重试一次。时间为UTC。永久拒收及投递结果不确定的邮件不进入自动重发。</p><DataTable :rows="data.mail_problems||[]" :columns="cols('kind:任务类型,source_id:原任务编号,next_retry_at:下次重试（UTC）,slow_attempts:慢速排程次数,last_error:故障原因')"/><p v-if="!data.mail_problems?.length">当前没有等待慢速重试的邮件。</p></article>
  <article class="panel"><h2>备份与恢复</h2><p>{{health[data.backup?.status]||data.backup?.status}} · {{data.backup?.detail}}</p><p>恢复工具只写全新目录，校验文件及数据库后进入恢复核对模式。旧邮件任务隔离，旧Redis队列不自动回放。恢复副本可独立登录检查。</p><p>测试知识库和本地试运行分别存储；模拟申请与成交不计入正式结果。</p></article>
  <p><RouterLink to="/rental-trial">进入本地试运行</RouterLink> · <RouterLink to="/rental-work">返回跟进工作台</RouterLink></p>
 </template>
 <template v-else>
  <el-alert title="本地试运行：只保存来信、拟回复和审核记录；不会创建邮件任务或真实申请。模型识别准确率与真实成交尚未验收。" type="warning" :closable="false"/>
  <div class="stats"><article><strong>{{data.metrics?.turns||0}}</strong><span>演练轮次</span></article><article><strong>{{data.metrics?.pending||0}}</strong><span>待审核</span></article><article><strong>{{data.metrics?.approved||0}}</strong><span>审核通过</span></article><article><strong>{{data.metrics?.rejected||0}}</strong><span>驳回</span></article><article><strong>{{data.metrics?.approval_rate==null?'—':(100*data.metrics.approval_rate).toFixed(0)+'%'}}</strong><span>已审核建议通过率（非租房成功率）</span></article></div>
  <p>人工标记（仅演练）：已评估来信 {{data.metrics?.evaluated_incoming||0}}，有效来信 {{data.metrics?.effective_incoming||0}}，推荐新办公室的来信 {{data.metrics?.recommended_options||0}}，有申请记录的演练 {{data.metrics?.simulated_applications||0}}。旧演练未补记的数据不推测。</p>
  <FormPanel title="新建独立演练" :fields="[field('label','演练名称','text','',true)]" submit="新建（不发信）" @submit="emit('submit','/rental-trial/new',$event)"/>
  <div class="panel"><h2>演练记录</h2><p v-for="r in data.runs||[]" :key="r.id"><RouterLink :to="{path:'/rental-trial',query:{run_id:r.id}}">{{r.label}}</RouterLink> · {{statuses[r.status]||r.status}} · {{outcomes.find(o=>o.value===r.outcome)?.label||'尚未记录结果'}}</p><p v-if="!data.runs?.length">还没有演练，可使用下方内置合成场景逐轮检查。</p></div>
  <template v-if="run">
   <h2>{{run.label}} · {{statuses[run.status]||run.status}}</h2><a :href="endpoint('/rental-trial/'+run.id+'/export')">导出本轮审核及演练记录 JSON</a>
   <template v-if="run.status==='active'">
    <FormPanel :key="data.client_key" title="内置合成场景（无需填写识别JSON）" :fields="[hidden('client_key',data.client_key),select('scenario','本轮对方来信',data.scenarios||[],'questions')]" submit="生成拟回复，等待审核" @submit="emit('submit','/rental-trial/'+run.id+'/example',$event)"/>
    <p>完整沟通可依次选择：询问偏好 → 补充基础条件 → 补充服务 → 提供报价。每一轮都先人工审核。</p>
    <details class="panel"><summary>自定义离线来信与结构化结果</summary><FormPanel :key="'raw-'+data.client_key" :fields="[hidden('client_key',data.client_key),field('content','来信原文','textarea','',true),field('extraction','结构化结果 JSON（不调用模型）','textarea',sample,true)]" submit="生成本地拟回复" @submit="emit('submit','/rental-trial/'+run.id+'/draft',$event)"/></details>
   </template>
   <article v-for="turn in data.turns||[]" :key="turn.id" class="panel"><h3>第 {{turn.id}} 轮 · {{statuses[turn.decision]||turn.decision}}</h3><h4>对方来信</h4><pre>{{turn.content}}</pre><h4>拟回复（未发送）</h4><pre>{{turn.output.reply||'建议不自动回复'}}</pre><p>建议状态：{{turn.output.active_plan.status}}</p><p v-if="turn.reviewer">审核人：{{turn.reviewer}} · {{turn.note}}</p><details><summary>事实依据与处理建议</summary><pre>{{JSON.stringify(turn.output,null,2)}}</pre></details></article>
   <FormPanel v-if="pending" :key="'review-'+pending.id" title="审核当前处理建议（通过也不会发信）" :fields="[hidden('turn_id',pending.id),select('decision','审核结论',[{value:'approved',label:'通过本地处理建议'},{value:'rejected',label:'驳回，保留此前已审核状态'}],'approved'),select('incoming_effective','来信是否有效推进租赁',assessment),select('new_office_option','是否推荐了新办公室',assessment),field('reviewer','审核人','text','',true),field('note','审核依据 / 问题','textarea','',true)]" submit="保存审核" @submit="emit('submit','/rental-trial/'+run.id+'/review',$event)"/>
   <FormPanel v-if="!pending && run.status!=='closed'" :key="'outcome-'+run.outcome+run.status" title="记录模拟结果（与正式业务分开）" :fields="[select('outcome','演练结果',outcomes,'paused'),field('reviewer','记录人','text','',true),field('note','模拟结果依据','textarea','',true)]" submit="保存模拟结果" @submit="emit('submit','/rental-trial/'+run.id+'/outcome',$event)"/>
   <article v-if="run.outcome_history?.length" class="panel"><h3>模拟结果记录</h3><p v-for="(event,i) in run.outcome_history" :key="i">{{event.created_at}} · {{outcomes.find(o=>o.value===event.outcome)?.label}} · {{event.reviewer}}：{{event.note}}</p></article>
   <p v-if="run.outcome_note">演练结果记录：{{run.outcome_note}}</p>
  </template>
 </template>
</template>
