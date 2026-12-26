<script setup lang="ts">
import FormPanel,{type Field} from './FormPanel.vue'
import RentalProgress from './RentalProgress.vue'
import RentalApplication from './RentalApplication.vue'
import DataTable from './DataTable.vue'
import {useSession} from './api'
const session=useSession()
defineProps<{data:any}>()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const f=(name:string,label:string,type='text',value:any=''):Field=>({name,label,type,value})
const hidden=(name:string,value:any)=>f(name,'','hidden',value)
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const states:Record<string,string>={replied:'已投递至本地模拟信箱',retrying:'等待重试',ignored:'本轮不自动回复',handoff:'会话已暂停',failed:'失败',uncertain:'投递待核对'}
</script>
<template>
 <el-alert title="本地完整收发演练：全部使用虚拟联系人与合成识别结果，邮件只保存在本机。这里验证业务流程，不代表真实模型准确率或真实成交。" type="warning" :closable="false"/>
 <FormPanel title="新建虚拟房东" :fields="[{name:'label',label:'演练名称',required:true},{name:'with_profile',label:'使用合成公司申请信息（只用于本演练，不修改正式配置）',type:'checkbox',value:true}]" submit="新建独立联系人" @submit="emit('submit','/rental-simulation/new',$event)"/>
 <p v-for="run in data.runs||[]" :key="run.id"><RouterLink :to="{path:'/rental-simulation',query:{run_id:run.id}}">{{run.label}}</RouterLink></p>
 <template v-if="data.selected">
  <h2>{{data.selected.label}} · {{data.selected.peer}}</h2>
  <p>建议依次选择：询问偏好 → 基础条件 → 服务 → 报价 → 同意协商后的报价。逐轮会生成并投递至本机模拟信箱，更新现有联系人进度与专属回复档案。当前已归档 {{data.archive_count||0}} 封合成来信。</p>
  <FormPanel :key="'receive-'+data.client_key" title="虚拟房东发来下一封邮件" :fields="[hidden('run_id',data.selected.id),hidden('client_key',data.client_key),{name:'scenario',label:'来信场景',options:data.scenarios,value:'questions'},f('down','模拟邮件服务器故障','checkbox',false)]" submit="接收来信并运行回复流程" @submit="emit('submit','/rental-simulation/receive',$event)"/>
  <FormPanel v-if="data.messages.some((m:any)=>m.status==='retrying')" :key="'retry-'+data.client_key" title="推进模拟时间，重试上一封邮件" :fields="[hidden('run_id',data.selected.id),hidden('client_key',data.client_key),f('down','服务器仍然故障','checkbox',false)]" submit="推进到重试时刻并执行一次" @submit="emit('submit','/rental-simulation/retry',$event)"/>
  <p>推进时间仅作用于本演练的待重试邮件，不需要实际等待半小时。</p>
  <DataTable :rows="data.problems" :columns="cols('next_retry_at:下次重试UTC,slow_attempts:慢速排程次数,last_error:故障原因')"/>
  <RentalProgress v-if="data.board?.rental_application_progress" :data="data.board.rental_application_progress" :events="data.board.rental_application_progress.events||[]"/>
  <RentalApplication v-if="data.cases?.length" :cases="data.cases"/>
  <h2>来信与回复记录</h2><article v-for="message in data.messages" :key="message.id" class="panel"><h3>{{states[message.status]||message.status}}</h3><pre>{{message.question}}</pre><h4>拟回复 / 已模拟投递的回复</h4><pre>{{message.reply_body||'本轮没有自动回复'}}</pre><p>{{message.error_message}}</p></article>
  <h2>本地模拟发件箱（{{data.outbox.length}} 封）</h2><details v-for="message in data.outbox" :key="message.id" class="panel"><summary>{{message.subject}}</summary><p>邮件编号：{{message.message_id}} · 回复父邮件：{{message.parent_id}}</p><pre>{{message.body}}</pre></details>
  <FormPanel v-if="data.cases?.length&&!session.autonomous" :key="'case-'+data.client_key" title="历史模式结果记录" :fields="[hidden('run_id',data.selected.id),{name:'case_id',label:'申请',options:data.cases.map((c:any)=>({value:c.id,label:c.property_id+' · '+c.status})),value:data.cases[0].id},{name:'operation',label:'操作',options:[{value:'claim',label:'模拟人工接手'},{value:'submitted',label:'模拟提交申请'},{value:'leased',label:'模拟确认租到'},{value:'lost',label:'模拟未成交'}],value:'claim'},{name:'owner',label:'负责人',required:true},{name:'note',label:'依据 / 未成交原因',type:'textarea',required:true}]" submit="记录本地演练结果" @submit="emit('submit','/rental-simulation/case',$event)"/>
  <p>所有结果仅属于当前隔离演示实例。<RouterLink to="/inbox/follow-up">收件箱联系人进度</RouterLink> · <RouterLink to="/landlord-knowledge">房东回复档案</RouterLink> · <RouterLink to="/rental-applications">自动申请进度</RouterLink></p>
 </template>
</template>
