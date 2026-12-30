<script setup lang="ts">
import {useRoute,useRouter} from 'vue-router'
import DataTable from './DataTable.vue'
import PagePager from './PagePager.vue'
defineProps<{data:any}>()
const route=useRoute(),router=useRouter()
const categories=[['all','全部'],['sending','首询投递'],['reply','自动回复'],['system','系统调度']]
function navigate(category:string,page=1){router.push({path:'/operation-logs',query:{category,page}})}
</script>
<template>
 <section class="panel"><h2>运行日志</h2><p>按UTC时间记录发送尝试、失败、自动回复、每日限制顺延及暂停恢复；成功提交服务器不等于进箱。</p>
 <p v-if="data.daily?.enabled">加州 {{data.daily.local_day}}：今日已提交 {{data.daily.sent}} / {{data.daily.total_limit}} · 在途 {{data.daily.reserved}} · 待确认 {{data.daily.uncertain}}；每个收件人每日最多一封主动联系，协商回复另计。</p>
 <el-alert v-if="data.campaign?.status==='paused'" :title="'当前暂停：'+data.campaign.pause_reason+(data.campaign.resume_after?'；下次探测UTC '+data.campaign.resume_after:'')" type="warning" :closable="false"/>
 <div><el-button v-for="[key,label] in categories" :key="key" :type="data.category===key?'primary':'default'" @click="navigate(key)">{{label}}</el-button></div></section>
 <DataTable :rows="(data.rows||[]).map((r:any)=>({...r,_key:r.log_id}))" :columns="[{key:'created_at',label:'时间UTC'},{key:'level',label:'级别'},{key:'category',label:'类别'},{key:'job_id',label:'发送任务'},{key:'recipient',label:'联系人'},{key:'action',label:'事件/状态'},{key:'detail',label:'原因与说明'}]"/>
 <PagePager :page="data.page||1" :total="data.total||0" @change="navigate(String(route.query.category||'all'),$event)"/>
</template>
