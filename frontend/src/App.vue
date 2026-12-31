<script setup lang="ts">
import {computed,ref,watch,nextTick} from 'vue'
import {useRoute,useRouter} from 'vue-router'
import {Message,Promotion,ChatDotRound,Collection,House,FolderOpened,Fold,Expand,ArrowRight} from '@element-plus/icons-vue'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import {useSession} from './api'
const s=useSession(),route=useRoute(),router=useRouter()
const collapsed=ref(false),mobileOpen=ref(false),menu=ref()
const expandedGroups=ref(['reply','send'])
function opened(id:string){if(!collapsed.value&&!expandedGroups.value.includes(id))expandedGroups.value.push(id)}
function closed(id:string){if(!collapsed.value)expandedGroups.value=expandedGroups.value.filter(x=>x!==id)}
watch(collapsed,async value=>{if(!value){await nextTick();for(const id of expandedGroups.value)menu.value?.open(id)}})
const groups=[
 {id:'reply',label:'租赁业务',icon:ChatDotRound,items:[['/inbox/follow-up','收件箱'],['/rental-work','自动租赁工作台'],['/rental-contacts','联系人与档案'],['/call-requests','电话跟进']]},
 {id:'send',label:'发信管理',icon:Promotion,items:[['/accounts','发件邮箱'],['/quick-send','批量联系'],['/jobs','投递记录']]},
 {id:'knowledge',label:'参考资料',icon:Collection,items:[['/knowledge','房源资料'],['/reply-knowledge','内部参考'],['/reply-memory','历史回复知识库'],['/company-knowledge','公司资料库']]},
 {id:'tools',label:'测试与运维',icon:FolderOpened,items:[['/rental-simulation','测试中心'],['/rental-ops','运行与备份'],['/operation-logs','运行日志']]}
]
const aliases:Record<string,string>={'/overview/replies':'/inbox/follow-up','/rental-applications':'/rental-work','/landlord-knowledge':'/rental-contacts','/landlord-test-knowledge':'/rental-simulation','/rental-lab':'/rental-simulation','/rental-trial':'/rental-simulation','/backups':'/rental-ops','/auto-reply/logs':'/jobs'}
const active=computed(()=>route.path.startsWith('/inbox')?'/inbox/follow-up':aliases[route.path]||groups.flatMap(g=>g.items).find(([path])=>route.path===path||route.path.startsWith(path+'/'))?.[0]||route.path)
const group=computed(()=>groups.find(g=>g.items.some(([path])=>path===active.value)))
const currentName=computed(()=>group.value?.items.find(([path])=>path===active.value)?.[1]||({'/':'工作概览','/backups':'数据备份'}[route.path])||'工作台')
watch(()=>route.path,()=>{mobileOpen.value=false;if(group.value&&!collapsed.value)menu.value?.open(group.value.id)})
function navigate(path:string){router.push(path);mobileOpen.value=false}
</script>
<template>
 <el-config-provider :locale="zhCn"><div class="app-shell" :class="{'sidebar-collapsed':collapsed,'mobile-open':mobileOpen,'guest-shell':!s.authenticated}">
  <div v-if="mobileOpen" class="sidebar-mask" @click="mobileOpen=false"/>
  <aside v-if="s.authenticated" class="app-sidebar">
   <RouterLink to="/" class="brand"><span class="brand-mark"><el-icon :size="23"><Message/></el-icon></span><span v-if="!collapsed" class="brand-copy"><b>MailPilot<span class="brand-dot">.</span></b><small>邮件自动化工作台</small></span></RouterLink>
   <div v-if="!collapsed" class="nav-caption">工作空间</div>
   <el-menu ref="menu" :default-active="active" :default-openeds="expandedGroups" @open="opened" @close="closed" :collapse="collapsed" :collapse-transition="false" @select="navigate" class="nav-tree">
    <el-menu-item index="/"><el-icon><House/></el-icon><template #title>概览</template></el-menu-item>
    <el-sub-menu v-for="g in groups" :key="g.id" :index="g.id"><template #title><el-icon><component :is="g.icon"/></el-icon><span>{{g.label}}</span></template><el-menu-item v-for="[path,label] in g.items" :key="path" :index="path">{{label}}</el-menu-item></el-sub-menu>
   </el-menu>
   <div class="sidebar-bottom" v-if="!collapsed"><span class="workspace-symbol">M</span><div><b>邮件工作空间</b><small>{{s.demo?'本地模拟环境':'MailPilot Workspace'}}</small></div></div>
  </aside>
  <div class="workspace-container">
   <div v-if="s.authenticated" class="topbar">
    <el-button class="desktop-menu-toggle" text :icon="collapsed?Expand:Fold" :aria-label="collapsed?'展开导航':'收起导航'" @click="collapsed=!collapsed"/>
    <el-button class="mobile-menu-toggle" text :icon="Expand" aria-label="打开导航" @click="collapsed=false;mobileOpen=!mobileOpen"/>
    <el-breadcrumb :separator-icon="ArrowRight"><el-breadcrumb-item>工作空间</el-breadcrumb-item><el-breadcrumb-item v-if="group">{{group.label}}</el-breadcrumb-item><el-breadcrumb-item>{{currentName}}</el-breadcrumb-item></el-breadcrumb>
    <div class="topbar-user"><el-tag v-if="s.demo||s.operatingMode!=='live'" type="warning" effect="light" round>{{s.operatingMode==='recovery'?'恢复核对':'本地演练'}}</el-tag><el-tag v-else type="success" effect="light" round>正式业务</el-tag><span class="workspace-label">邮件管理平台</span><el-avatar :size="32">AD</el-avatar><span>管理员</span></div>
   </div>
   <main class="workspace-main"><RouterView/></main>
  </div>
 </div></el-config-provider>
</template>
