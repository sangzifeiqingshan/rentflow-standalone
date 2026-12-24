<script setup lang="ts">
import {reactive,ref} from 'vue'
import {UploadFilled,Check} from '@element-plus/icons-vue'
export type Field={name:string,label:string,type?:string,required?:boolean,multiple?:boolean,options?:{value:string|number,label:string}[],value?:any}
const props=defineProps<{title?:string,fields:Field[],initial?:Record<string,any>,submit?:string,confirm?:string}>()
const emit=defineEmits<{submit:[data:FormData]}>()
const values=reactive<Record<string,any>>({})
for(const f of props.fields)values[f.name]=props.initial?.[f.name]??f.value??(f.multiple?[]:f.type==='checkbox'?false:'')
const formRef=ref()
const files=ref<Record<string,File[]>>({})
function chosen(name:string,e:Event){files.value[name]=Array.from((e.target as HTMLInputElement).files||[]);values[name]=files.value[name].length?String(files.value[name].length):''}
function rules(f:Field){return f.required?[{required:true,message:`请填写${f.label}`,trigger:['blur','change']}]:[]}
async function send(){
 if(!await formRef.value?.validate().catch(()=>false))return
 if(props.confirm&&!window.confirm(props.confirm))return
 const data=new FormData()
 for(const f of props.fields){
  if(f.type==='file'){for(const v of files.value[f.name]||[])data.append(f.name,v);continue}
  const v=values[f.name]
  if(f.type==='checkbox'){if(v)data.append(f.name,'1');continue}
  if(Array.isArray(v))for(const x of v)data.append(f.name,String(x));else data.append(f.name,String(v??''))
 }
 emit('submit',data)
}
</script>
<template>
 <el-form ref="formRef" :model="values" label-position="top" @submit.prevent="send" class="panel form-panel">
  <div v-if="title" class="panel-heading"><h2>{{title}}</h2></div>
  <div class="form-grid">
   <template v-for="f in fields" :key="f.name">
    <input v-if="f.type==='hidden'" type="hidden" :value="values[f.name]">
    <el-form-item v-else :label="f.label" :prop="f.name" :rules="rules(f)" :class="{'full-field':f.type==='textarea'||f.type==='file'||f.multiple}">
     <el-input v-if="f.type==='textarea'" v-model="values[f.name]" type="textarea" :rows="4" :placeholder="'请输入'+f.label"/>
     <el-select :empty-values="[null,undefined]" v-else-if="f.options" v-model="values[f.name]" :multiple="f.multiple" filterable :collapse-tags="f.multiple" :collapse-tags-tooltip="f.multiple" :max-collapse-tags="3" :placeholder="'请选择'+f.label" style="width:100%"><el-option v-for="o in f.options" :key="o.value" :value="o.value" :label="o.label"/></el-select>
     <div v-else-if="f.type==='file'" class="file-drop"><el-icon :size="28"><UploadFilled/></el-icon><div class="file-copy"><strong>选择要导入的文件</strong><small>{{files[f.name]?.map(x=>x.name).join('、')||'支持的格式与原有导入规则保持一致'}}</small></div><input :aria-label="f.label" type="file" :multiple="f.multiple" @change="chosen(f.name,$event)"></div>
     <el-checkbox v-else-if="f.type==='checkbox'" v-model="values[f.name]">{{f.label}}</el-checkbox>
     <el-input v-else v-model="values[f.name]" :type="f.type||'text'" :show-password="f.type==='password'" :placeholder="'请输入'+f.label" :autocomplete="f.type==='password'?'new-password':undefined"/>
    </el-form-item>
   </template>
  </div>
  <div class="form-footer"><el-button type="primary" native-type="submit" :icon="Check">{{submit||'保存'}}</el-button></div>
 </el-form>
</template>
