<script setup lang="ts">
import {endpoint} from './api'
import FormPanel from './FormPanel.vue'
defineProps<{data:any}>()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const statuses=[{value:'pending',label:'待分配'},{value:'assigned',label:'已分配'},{value:'done',label:'已跟进'}]
</script>
<template>
 <article class="panel"><p>待分配 {{data.counts?.pending||0}} · 已分配 {{data.counts?.assigned||0}} · 已跟进 {{data.counts?.done||0}}</p><p>集中保存对方的电话请求、号码和来源，供业务员沟通；系统不自动拨号或承诺通话时间，邮件协商继续。</p><p><RouterLink to="/call-requests">待分配</RouterLink> · <RouterLink to="/call-requests?status=all">全部事项</RouterLink> · <a :href="endpoint('/call-requests/export')">导出给业务员的CSV</a></p></article>
 <el-empty v-if="!data.requests?.length" description="暂无对应电话事项"/>
 <article class="panel" v-for="item in data.requests||[]" :key="item.id"><h2>#{{item.id}} {{item.recipient}}</h2><p>我方邮箱：{{item.account_email}}</p><p>对方号码（从原文提取，未核验）：{{item.phone_numbers.join(' / ')||'未提供，请业务员核对'}}</p><pre>{{item.request_text}}</pre><RouterLink v-if="item.reply_id" :to="'/inbox/replies/'+item.reply_id">打开来源邮件及租赁进度</RouterLink><FormPanel :fields="[{name:'status',label:'状态',value:item.status,options:statuses},{name:'assignee',label:'跟进业务员',value:item.assignee},{name:'note',label:'沟通备注',type:'textarea',value:item.note}]" submit="保存跟进情况" @submit="emit('submit','/call-requests/'+item.id,$event)"/></article>
</template>
<style scoped>pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>
