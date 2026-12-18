window.assignProjectDids = async function(project, milestone, api) {
  const path = '/api/projects/'+project.id+'/dids';
  const info = await api(path);
  const dlg = document.createElement('dialog');
  dlg.style.cssText='width:min(660px,94vw);max-height:90vh;overflow:auto;border:1px solid #d5e4da;border-radius:18px;padding:24px;color:#153d30';
  dlg.innerHTML = `
    <small>GO LIVE &amp; CLOSEOUT · TEST CUSTOMER #1996</small>
    <h2>Add DIDs to Rev</h2>
    <p id="did-info"></p>
    <label>Upload one column of numbers (.csv or .txt)
      <input type="file" accept=".csv,.txt" id="did-file">
    </label>
    <label style="display:block;margin-top:12px">Project DIDs · up to 100
      <textarea id="did-list" rows="5" maxlength="5000" placeholder="2485550100&#10;2485550101" style="width:100%"></textarea>
    </label>
    <small>Paste one per line or separate with commas. Uploading replaces this list. Sending saves the list on the project and keeps existing Rev assignments.</small>
    <label style="display:block;margin-top:16px">Number Group for new DIDs
      <select id="did-group" style="width:100%"><option value="0">Existing inventory only</option></select>
    </label>
    <div id="did-rows" style="max-height:185px;overflow:auto;margin-top:12px"></div>
    <p role="status" style="font-weight:600"></p>
    <div style="display:flex;gap:10px;justify-content:flex-end">
      <button class="secondary" id="did-cancel">Cancel</button>
      <button class="primary" id="did-next">Preview numbers</button>
    </div>`;
  const el = selector=>dlg.querySelector(selector);
  const list=el('#did-list'), file=el('#did-file'), group=el('#did-group'), rows=el('#did-rows');
  const next=el('#did-next'), cancel=el('#did-cancel'), status=el('[role=status]');
  el('#did-info').textContent=project.project_name+' → Service #2358 · '+info.assigned+' already assigned';
  list.value=project.dids||'';
  for (const g of info.groups) group.add(new Option('#'+g.id+' · '+g.name,g.id));
  let review=null, busy=false, effort=null;
  function reset(){
    review=null; rows.replaceChildren(); status.textContent=''; next.textContent='Preview numbers';
  }
  function lock(value){
    busy=value;
    for(const input of [list,file,group,next,cancel]) input.disabled=value;
  }
  list.oninput=group.onchange=reset;
  file.onchange=async()=>{
    const f=file.files[0]; if(!f)return;
    reset(); lock(true);
    try{
      if(f.size>10000 || !/\.(csv|txt)$/i.test(f.name))throw Error('Use a small CSV or text file.');
      const text=await f.text();
      if(text.length>5000)throw Error('File too long. Upload up to 100 numbers.');
      list.value=text;
    }catch(e){status.textContent=e.message}
    finally{file.value=''; lock(false)}
  };
  document.body.append(dlg); dlg.showModal();
  return new Promise(resolve=>{
    function finish(value){dlg.remove(); resolve(value)}
    cancel.onclick=()=>finish(false);
    dlg.oncancel=e=>{e.preventDefault();if(!busy)finish(false)};
    next.onclick=async()=>{
      lock(true);
      try {
        const batch={numbers:list.value,group:Number(group.value)};
        if(!review){
          if(!list.value.trim())throw Error('Enter or upload numbers first.');
          status.textContent='Checking Rev inventory…';
          const data=await api(path+'/preview',{method:'POST',body:JSON.stringify(batch)});
          rows.replaceChildren();
          for(const [number,label] of data.display){
            const row=document.createElement('div');
            row.style.cssText='display:flex;justify-content:space-between;gap:12px;padding:8px;border-bottom:1px solid #dfebdf';
            const name=document.createElement('b');name.textContent=number;
            const detail=document.createElement('span');detail.textContent=label;
            row.append(name,detail);rows.append(row);
          }
          if(!data.proof){status.textContent='Resolve the flagged numbers or select a Number Group before sending.';return}
          review=data;
          status.textContent=data.count+' to assign · '+(data.total-data.count)+' already attached. No product quantity changes.';
          next.textContent='Record effort';
        }else if(next.textContent==='Record effort'){
          effort=await window.collectProjectLabor({milestone,workItems:project.work_items||[],submitLabel:'Continue to confirmation'});
          if(!effort)return;
          next.textContent=review.count?'Send to Rev & complete':'Verify & complete';
          status.textContent='Confirm '+review.total+' DIDs on service #2358. '+review.count+' will be added.';
        }else{
          status.textContent='Verifying assignments with Rev…';
          await api('/api/milestones/'+milestone.id,{method:'PATCH',body:JSON.stringify({
            status:'Complete',actual_labor:effort,did_batch:{...batch,proof:review.proof}
          })});
          finish(true);
        }
      }catch(e){reset();status.textContent=e.message}
      finally{lock(false)}
    };
  });
};
