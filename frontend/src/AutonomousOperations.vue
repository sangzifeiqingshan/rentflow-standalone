<script setup lang="ts">
import FormPanel from './FormPanel.vue'
import RentalApplication from './RentalApplication.vue'
import DataTable from './DataTable.vue'
import {endpoint} from './api'
defineProps<{data:any,page:string}>()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const cols=(s:string)=>s.split(',').map(v=>{const [key,label]=v.split(':');return {key,label}})
const states:Record<string,string>={open:'自动排程中',blocked:'等待条件或配置',queued:'已排队',sent:'已发送',done:'已处理',superseded:'已被新进展替代',cancelled:'已取消',uncertain:'投递待核对',exhausted:'本轮跟进已结束'}
const taskNames:Record<string,string>={auto_fee:'自动议价',no_reply:'自动跟进',promise:'等待对方承诺',condition:'协商前置条件',opening:'自动询价',auto_application:'自动申请',model_retry:'模型连接自动恢复'}
</script>
<template>
 <el-alert title="甲方自动租赁流程：自动回复、补问、议价、寻找替代办公室及推进申请，不设置逐单人工审核或接手节点。明确停止联系仍会生效。" type="success" :closable="false"/>
 <p>月租上限5000美元；拍摄与门牌合并报价、代收信与拍照合并月费均优先协商50美元，最高100美元。低于50美元不抬价；押付优先押一付一。</p>
 <article class="panel"><h2>自动推进流程</h2><p>确认商业与独立办公条件 → 确认独立水电及账单 → 自动协商押付、视频、收信与费用 → 自动准备并发送已配置的申请信息 → 等待申请回执和合同 → 按签约、支付及交付接口的真实结果继续推进。</p><p>资料或接口未配置时显示具体缺项，系统继续处理其他联系人；不会用“转人工”结束，也不会把条件谈妥写成已签约、付款或租到房子。</p></article>
 <details v-if="page==='rental_work'" class="panel"><summary>自动执行参数（一次配置，后续自动使用）</summary>
  <FormPanel :key="JSON.stringify(data.autonomy_policy)" title="费用边界与申请信息" :fields="[{name:'service_offer',label:'服务优先还价 USD',type:'number',value:data.autonomy_policy?.service_offer??50},{name:'video_total_limit',label:'三项视频及门牌服务一次性合计上限 USD',type:'number',value:data.autonomy_policy?.video_total_limit??100},{name:'mail_monthly_limit',label:'代收与拍照每月合计上限 USD',type:'number',value:data.autonomy_policy?.mail_monthly_limit??100},{name:'company_profile',label:'可自动发送给已确认房东的真实公司申请信息（未配置请留空）',type:'textarea',value:data.autonomy_policy?.company_profile||''}]" submit="保存自动执行参数" @submit="emit('submit','/rental-work/autonomy-policy',$event)"/>
 </details>
 <p><a :href="endpoint('/rental-work/export')">导出条件、费用与自动处理记录</a> · <RouterLink to="/rental-simulation">本地自动收发演练</RouterLink></p>
 <h2>自动租赁进度</h2><el-empty v-if="!(data.cases||data.applications)?.length" description="暂无租赁会话；收到房东或经纪人回复后自动推进"/>
 <article v-for="item in data.cases||data.applications||[]" :key="item.id" class="panel"><h3>{{item.office_reference||item.property_id}} · {{item.recipient}}</h3><p><el-tag>{{item.automation?.phase_label||'自动核对条件'}}</el-tag> {{item.automation?.next_action}}</p><el-alert v-if="item.automation?.configuration_missing?.length" :title="'等待配置：'+item.automation.configuration_missing.join('、')" type="info" :closable="false"/><RentalApplication :cases="[item]"/><RouterLink :to="'/inbox/follow-up/'+item.account_id+'/'+encodeURIComponent(item.recipient)">查看联系人流程图与往来原文</RouterLink></article>
 <template v-if="page==='rental_work'"><h2>系统任务</h2><DataTable :rows="(data.tasks||[]).filter((t:any)=>!['handoff','fee_decision','human_reply','contact_review','return_question'].includes(t.kind)).map((t:any)=>({...t,kind_label:taskNames[t.kind]||t.kind,status_label:states[t.status]||t.status}))" :columns="cols('recipient:联系人,kind_label:自动事项,status_label:状态,due_at:下次处理UTC,note:说明')"/><h2>已收材料</h2><p>收到不等于核验通过。系统保留文件与来源，签约、付款及交付结果需有可核验的接口回执。</p><DataTable :rows="data.materials||[]" :columns="cols('case_id:案件,material_type:材料,status:状态,filename:文件,note:说明')"/></template>
</template>
