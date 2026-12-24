<script setup lang="ts">
defineProps<{page:number,total:number,label?:string}>()
defineEmits<{change:[page:number]}>()
</script>
<template><div class="pagination page-pager" :aria-label="label||'分页'"><span class="pagination-summary">每页 50 条</span><el-pagination background :current-page="page" :total="total" :page-size="50" :pager-count="5" layout="total, prev, pager, next, jumper" @current-change="$emit('change',$event)"/></div></template>
