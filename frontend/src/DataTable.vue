<script setup lang="ts">
defineProps<{rows:any[],columns:{key:string,label:string}[]}>()
function value(v:any){return Array.isArray(v)?v.map(x=>typeof x==='object'?JSON.stringify(x):x).join('；'):typeof v==='object'&&v!==null?JSON.stringify(v):v??'—'}
const statusLabels:Record<string,string>={queued:'等待发送',sent:'发送成功',failed:'失败',cancelled:'已取消',sending:'发送中',processing:'处理中',retrying:'等待重试',replied:'回复成功',ignored:'已忽略',ready:'已整理',waiting_customer:'等待客户回复',paused:'已暂停',handoff:'已暂停',completed:'已完成'}
function tagType(v:any){return ['sent','replied','ready','已获得','completed'].includes(v)?'success':['failed','失败'].includes(v)?'danger':['queued','retrying','paused','待核对'].includes(v)?'warning':v==='ignored'||v==='未获得'?'info':'primary'}
const isStatus=(key:string)=>['status','thread_state','information_label'].includes(key)
const displayedStatus=(row:any,key:string)=>key==='status'&&row.delivery_stage==='unknown'?'投递结果待核对':statusLabels[row[key]]||row[key]
const width=(key:string)=>key==='id'||key.endsWith('_count')||key==='attempts'?80:key.includes('status')||key==='information_label'?120:key.includes('date')||key.endsWith('_at')||key==='latest_reply'?175:190
</script>
<template>
 <div class="table-wrap">
  <el-table :data="rows" :row-key="(row:any)=>row._key??row.id" :stripe="false" style="width:100%" table-layout="fixed" empty-text="暂无记录">
   <el-table-column v-for="c in columns" :key="c.key" :prop="c.key" :label="c.label" :min-width="width(c.key)">
    <template #default="{row}"><el-tag disable-transitions v-if="isStatus(c.key) && row[c.key]!=null" :type="tagType(row[c.key])" effect="light" round>{{displayedStatus(row,c.key)}}</el-tag><span v-else :class="{'numeric-cell':c.key==='id'||c.key.endsWith('_count')}">{{value(row[c.key])}}</span></template>
   </el-table-column>
   <el-table-column v-if="$slots.actions" label="操作" :min-width="110" fixed="right"><template #default="{row}"><div class="table-actions"><slot name="actions" :row="row"/></div></template></el-table-column>
   <template #empty><el-empty description="暂无记录" :image-size="74"/></template>
  </el-table>
 </div>
</template>
