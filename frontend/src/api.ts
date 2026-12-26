import {defineStore} from 'pinia'
export const useSession=defineStore('session',{state:()=>({csrf:'',authenticated:false,demo:false,operatingMode:'live',autonomous:true})})
export function endpoint(path:string){return '/api/ui'+(path.startsWith('/')?path:'/'+path)}
export async function readPage(path:string, signal?:AbortSignal){
 const r=await fetch(endpoint(path),{credentials:'same-origin',cache:'no-store',signal})
 const d=await r.json();if(!r.ok)throw Error(d.error||'读取失败');return d
}
export async function postForm(path:string, data:FormData){
 const r=await fetch(endpoint(path),{method:'POST',body:data,credentials:'same-origin'})
 const d=await r.json();if(!r.ok)throw Error(d.error||d.messages?.map((m:any)=>m[1]).join('；')||`操作失败（${r.status}）`);return d
}
