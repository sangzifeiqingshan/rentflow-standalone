<script setup lang="ts">
import DataTable from './DataTable.vue'
import {endpoint} from './api'
defineProps<{data:Record<string,any>}>()
const names:Record<string,string>={identity_private:'个人证件（私密）',registration:'注册文件',tax:'税务文件',source_profile:'原始资料文本',reference:'参考附件'}
const cols=(s:string)=>s.split(',').map(x=>{const [key,label]=x.split(':');return {key,label}})
</script>
<template>
 <div class="panel"><p>已保存 <b>{{data.total}}</b> 家公司 · <b>{{data.files_total}}</b> 份公司原文件 · 已对应 <b>{{data.bound_total}}</b> 个发件邮箱</p><p>{{data.note}}</p><p v-if="!data.bound_total">等待公司与邮箱对应表。当前未自动选用任何一家公司的身份；配置对应关系后，同一会话会固定使用相应公司资料。</p><form method="get"><label>查询公司名称或委托编号 <input name="q" :value="data.query" maxlength="100"/></label> <el-button native-type="submit">查询</el-button></form></div>
 <div v-if="data.selected" class="panel"><h2>{{data.selected.legal_name}}</h2><p>对应邮箱：{{data.selected.mailboxes.join('、')||'尚未对应'}}</p><p>来源：{{data.selected.source_file}} 第 {{data.selected.source_row}} 行</p><details><summary>来源校验值</summary><code>{{data.selected.source_sha256}}</code></details><dl class="company-fields"><template v-for="field in data.selected.fields" :key="field.label"><dt>{{field.label}}</dt><dd>{{field.value||'未提供'}}</dd></template></dl><h3>公司原文件</h3><p>这些文件保存在私有资料库中，仅供登录后查阅；导入不会自动将证件或文件发送给对方。</p><DataTable :rows="data.selected.files.map((f:any)=>({...f,category_label:names[f.category]||f.category}))" :columns="cols('filename:文件,category_label:类别,size_bytes:字节数')"><template #actions="{row}"><a :href="endpoint('/company-knowledge/files/'+row.id+'/download')">下载原件</a></template></DataTable></div>
 <DataTable :rows="data.companies||[]" :columns="cols('source_key:委托编号,legal_name:公司名称,file_count:原文件数,mailbox_count:对应发件邮箱数')"><template #actions="{row}"><RouterLink :to="{path:'/company-knowledge',query:{company:row.id,q:data.query||undefined}}">查看公司资料</RouterLink></template></DataTable>
</template>
<style scoped>.company-fields{display:grid;grid-template-columns:150px minmax(0,1fr);gap:10px 16px}.company-fields dd{margin:0;overflow-wrap:anywhere}.company-fields dt{color:#66758e}code{overflow-wrap:anywhere}</style>
