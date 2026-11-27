(async () => {
 const originalFetch = window.fetch.bind(window);
 const pagination = {page:1,page_size:200,total:3,total_pages:1};
 const agent = {agent_id:3,name:'事件分类视觉验收（测试数据）',role:'研究员',status:'active',auto_level:'suggest',engine:'codex',online:true,autoexec_enabled:false,history_summary:{total:3,latest_at:null},mandate:{max_position_pct:0.2,max_gross_pct:1,max_daily_loss_pct:0.05,max_trades_per_day:10}};
 window.fetch = async (input, options) => {
  const path = new URL(typeof input === 'string' ? input : input.url, location.origin).pathname;
  let data;
  if (path === '/api/v1/auth/me') data={id:1,username:'visual-fixture',display_name:'视觉验收',status:'active'};
  else if (path === '/api/v1/my/agents/3') data=agent;
  else if (path === '/api/v1/my/agents/3/actions') data={items:['human.directive','market.limit_up','schedule.open'].map((type,i)=>({kind:'run',category:'system',at:'2026-11-27T10:00:00+08:00',title:['人工指令','涨停','开盘'][i],event_type:type,event_id:i+1,trace_id:null,severity:2,detail:{run_id:i+1,state:'ok',outcome:'noop'},subject:{type:'agent',id:'3'},related:[],outputs:[],output_count:0})),pagination,count:3};
  else if (path === '/api/v1/market/index-snapshot') data={fact:{indexes:['上证指数','深证成指','创业板指','科创50','北证50','沪深300'].map((name,i)=>({key:String(i),name,price:3200+i,change_pct:0.01-i*0.003}))}};
  else if (path.startsWith('/api/v1/')) data={items:[],pagination,count:0,total:0,by_severity:{},fact:{items:[]}};
  else return originalFetch(input,options);
  return new Response(JSON.stringify({code:0,message:'ok',data}),{headers:{'Content-Type':'application/json'}});
 };
 const {useAuthStore}=await import('/src/lib/auth-storage.ts');
 useAuthStore.getState().setToken('local-visual-fixture');
 history.pushState({},'', '/me/agents/3?tab=dynamic');dispatchEvent(new PopStateEvent('popstate'));
 return 'Installed local visual fixture, no server mutations';
})()

