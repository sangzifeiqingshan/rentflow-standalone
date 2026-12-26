<script setup lang="ts">
import FormPanel,{type Field} from './FormPanel.vue'
const props=defineProps<{data:any}>()
const emit=defineEmits<{submit:[path:string,data:FormData]}>()
const fields=():Field[]=>[
 ...['smtp_host','smtp_port','imap_host','imap_port'].map(name=>({name,label:({smtp_host:'发信服务器 SMTP',smtp_port:'发信端口',imap_host:'收信服务器 IMAP',imap_port:'收信端口'} as any)[name],type:name.endsWith('port')?'number':'text',value:props.data.draft.values[name]||''})),
 ...['security','imap_security'].map(name=>({name,label:name==='security'?'发信加密方式':'收信加密方式',options:[{value:'starttls',label:'STARTTLS'},{value:'ssl',label:'SSL/TLS'}],value:props.data.draft.values[name]||(name==='security'?'starttls':'ssl')})),
 {name:'password',label:'更新密码/授权码（留空保留）',type:'password',value:''}]
</script>
<template><h2>{{data.draft.email_address}} · 待配置邮箱</h2><el-alert :title="data.draft.config_issue||'配置已保存，等待连接验证'" type="info" :closable="false"/><p>此账号未进入发件账号池，不会自动收发邮件。保存配置不会测试连接；服务器恢复后再手动验证。</p><FormPanel :key="data.form_key" :fields="fields()" submit="保存配置，不连接服务器" @submit="emit('submit','/accounts/drafts/'+data.draft.id,$event)"/><FormPanel :fields="[]" submit="测试真实连接，通过后启用" @submit="emit('submit','/accounts/drafts/'+data.draft.id+'/activate',$event)"/><p><RouterLink to="/rental-simulation">先用虚拟房东做本地收发演练</RouterLink> · <RouterLink to="/accounts">返回邮箱列表</RouterLink></p></template>
