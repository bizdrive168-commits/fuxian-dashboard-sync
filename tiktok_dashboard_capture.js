(() => {
 window.__dashboardCapture = {}; window.__dashboardRequests = {};
 if (window.__dashboardCaptureInstalled) return true;
 window.__dashboardCaptureInstalled = true;
 const matches = url => ['us_overview_day_trend','us_overview_stats','post_overview_stat'].find(s => String(url).includes(s));
 const open = XMLHttpRequest.prototype.open;
 XMLHttpRequest.prototype.open = function(method,url,...args) { this.__dashboardKind=matches(url); this.__dashboardUrl=String(url); this.__dashboardMethod=method; return open.call(this,method,url,...args); };
 const send = XMLHttpRequest.prototype.send;
 XMLHttpRequest.prototype.send = function(...args) { if(this.__dashboardKind) window.__dashboardRequests[this.__dashboardKind]={url:this.__dashboardUrl,method:this.__dashboardMethod,body:args[0]}; if(this.__dashboardKind) this.addEventListener('load',()=>{try {window.__dashboardCapture[this.__dashboardKind]=JSON.parse(this.responseText)}catch{}},{once:true});return send.apply(this,args); };
 const originalFetch = window.fetch;
 window.fetch = async function(...args) { const response = await originalFetch.apply(this,args);const kind=matches(args[0]?.url||args[0]);if(kind) window.__dashboardRequests[kind]={url:String(args[0]?.url||args[0]),method:args[1]?.method||"GET",body:args[1]?.body};if(kind)response.clone().json().then(b=>window.__dashboardCapture[kind]=b).catch(()=>{});return response; };
 return true;
})()
