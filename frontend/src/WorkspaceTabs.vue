<script setup lang="ts">
import {computed} from 'vue'
import {useRoute} from 'vue-router'
const route=useRoute()
const sets=[
 {paths:['/rental-contacts','/landlord-knowledge'],items:[['/rental-contacts','联系人管理'],['/rental-contacts?tab=archive','往来档案']]},
 {paths:['/rental-work','/rental-applications'],items:[['/rental-work','全部进度'],['/rental-work?view=applications','申请与办理'],['/rental-work?view=tasks','自动任务'],['/rental-work?view=materials','申请与房东材料'],['/rental-work?view=settings','执行设置']]},
 {paths:['/rental-simulation','/rental-lab','/landlord-test-knowledge'],items:[['/rental-simulation','完整自动演练'],['/rental-lab','单轮调试'],['/landlord-test-knowledge','隔离历史测试库']]},
 {paths:['/rental-ops','/backups'],items:[['/rental-ops','运行与恢复'],['/backups','备份文件']]},
 {paths:['/jobs','/auto-reply/logs'],items:[['/jobs','主动发信'],['/auto-reply/logs','自动回复']]}
]
const items=computed(()=>sets.find(s=>s.paths.includes(route.path))?.items||[])
function active(path:string){const [p,q]=path.split('?');const params=new URLSearchParams(q||'');return p===route.path&&(['view','tab'].every(k=>(route.query[k]||'')===(params.get(k)||'')))}
</script>
<template><nav v-if="items.length" class="workspace-tabs" aria-label="当前功能分栏"><RouterLink v-for="[path,label] in items" :key="path" :to="path" :class="{selected:active(path)}" :aria-current="active(path)?'page':undefined">{{label}}</RouterLink></nav></template>
<style scoped>.workspace-tabs{display:flex;flex-wrap:wrap;gap:8px;margin:0 0 22px;border-bottom:1px solid #e4e9f2;padding-bottom:12px}.workspace-tabs a{padding:10px 16px;border-radius:8px;color:#536582;text-decoration:none}.workspace-tabs a.selected{background:#eaf0ff;color:#3155e8;font-weight:600}</style>
