function splitNumberFile(text) {
  const lines=text.replace(/^\uFEFF/,'').trim().split(/\r\n?|\n/);
  const cells=line=>line.split(',').map(value=>value.trim().replace(/^"([^"]*)"$/,'$1').trim());
  const headers=cells(lines[0]).map(v=>v.toLowerCase());
  if(headers.length===1 && ['did','number','telephone number','phone number','voice did','fax number'].includes(headers[0])){
    const values=lines.slice(1).map(line=>{
      if(cells(line).length!==1)throw Error('Expected one column. Please use the template.');
      return cells(line)[0];
    }).join('\n');
    return headers[0]==='fax number'?{fax:values}:{voice:values};
  }
  if(headers.length===1 && !/[a-z]/i.test(lines[0]) && !lines.some(line=>line.includes(','))){
    return {voice:lines.map(line=>cells(line)[0]).join('\n')};
  }
  if(headers.length!==2 || !headers.includes('voice did') || !headers.includes('fax number'))
    throw Error('Keep both template headers, or upload one number per line.');
  const voice=[],fax=[];
  for(const line of lines.slice(1)){
    if(!line.trim())continue;
    const values=cells(line);
    if(values.length!==2)throw Error('Use two columns and one number per cell.');
    if(values[headers.indexOf('voice did')])voice.push(values[headers.indexOf('voice did')]);
    if(values[headers.indexOf('fax number')])fax.push(values[headers.indexOf('fax number')]);
  }
  return {voice:voice.join('\n'),fax:fax.join('\n')};
}

window.assignProjectDids = async function(project, milestone, api) {
  const path = '/api/projects/'+project.id+'/dids';
  const info = await api(path);
  const dlg = document.createElement('dialog');
  dlg.style.cssText='width:min(830px,94vw);max-height:90vh;overflow:auto;border:1px solid #d5e4da;border-radius:18px;padding:24px;color:#153d30';
  dlg.innerHTML = `
    <small>GO LIVE &amp; CLOSEOUT · TEST CUSTOMER #1996</small>
    <h2>Add voice and fax numbers</h2>
    <p id="did-info"></p>
    <a href="/static/Bullfrog-Numbers.csv" download="Bullfrog-Numbers.csv" style="display:inline-block;color:#175835;font-weight:700;margin-bottom:10px">↓ Download numbers template (.csv)</a>
    <small style="display:block;margin-bottom:14px">Open in Excel. Keep the headers, enter one number per cell and save as CSV. Leave unused cells blank.</small>
    <label>Upload template or single-column list (.csv or .txt)
      <input type="file" accept=".csv,.txt" id="did-file">
    </label>
    <label style="display:block;margin-top:12px">Voice DIDs
      <textarea id="did-list" rows="3" maxlength="5000" placeholder="2485550100&#10;2485550101" style="width:100%"></textarea>
    </label>
    <label style="display:block;margin-top:8px">Fax numbers
      <textarea id="did-fax" rows="3" maxlength="5000" placeholder="One fax number per line" style="width:100%"></textarea>
    </label>
    <small>Both columns go to the billing service. Fax numbers also go to the customer’s Fax Numbers field. Existing Rev numbers are kept. Up to 100 numbers total.</small>
    <label style="display:block;margin-top:16px">Number Group for new DIDs
      <select id="did-group" style="width:100%"><option value="0">Existing inventory only</option></select>
    </label>
    <div id="did-rows" style="max-height:185px;overflow:auto;margin-top:12px"></div>
    <style>
      #did-effort{border-top:1px solid #d5e4da;margin-top:12px;padding:12px 0}
      #did-effort .labor-entry>*{min-width:0}
      #did-effort .labor-entry input,#did-effort .labor-entry select{min-width:0;width:100%}
      @media(max-width:680px){#did-effort .labor-entry{grid-template-columns:1fr 1fr!important}}
    </style>
    <section id="did-effort" hidden></section>
    <div style="position:sticky;bottom:-24px;background:white;padding:10px 0 18px;border-top:1px solid #d5e4da">
    <p role="status" style="font-weight:600;margin:0 0 10px"></p>
    <div style="display:flex;gap:10px;justify-content:flex-end">
      <button class="secondary" id="did-cancel">Cancel</button>
      <button class="primary" id="did-next">Preview numbers</button>
    </div></div>`;
  const el = selector=>dlg.querySelector(selector);
  const list=el('#did-list'), fax=el('#did-fax'), file=el('#did-file'), group=el('#did-group'), rows=el('#did-rows');
  const next=el('#did-next'), cancel=el('#did-cancel'), status=el('[role=status]'), effortBox=el('#did-effort');
  el('#did-info').textContent=project.project_name+' → Service #2358 · '+info.assigned+' already assigned';
  list.value=project.dids||''; fax.value=project.fax_numbers||'';
  for (const g of info.groups) group.add(new Option('#'+g.id+' · '+g.name,g.id));
  let review=null, busy=false;
  const labor=window.projectLaborForm({inline:true,milestone,workItems:project.work_items||[]});
  labor.form.onsubmit=e=>e.preventDefault();
  effortBox.append(labor.form);
  function reset(){
    review=null; effortBox.hidden=true; rows.replaceChildren(); status.textContent=''; next.textContent='Preview numbers';
  }
  function lock(value){
    busy=value; effortBox.inert=value;
    for(const input of [list,fax,file,group,next,cancel]) input.disabled=value;
  }
  list.oninput=fax.oninput=group.onchange=reset;
  file.onchange=async()=>{
    const f=file.files[0]; if(!f)return;
    reset(); lock(true);
    try{
      if(f.size>10000 || !/\.(csv|txt)$/i.test(f.name))throw Error('Use a small CSV or text file.');
      const text=await f.text();
      if(text.length>5000)throw Error('File too long. Upload up to 100 numbers.');
      const parsed=splitNumberFile(text);
      if(!parsed.voice?.trim()&&!parsed.fax?.trim())throw Error('Enter numbers in the template first.');
      if(parsed.voice!==undefined)list.value=parsed.voice;
      if(parsed.fax!==undefined)fax.value=parsed.fax;
    }catch(e){status.textContent=e.message}
    finally{file.value=''; lock(false)}
  };
  document.body.append(dlg); dlg.showModal();
  return new Promise(resolve=>{
    function finish(value){dlg.remove(); resolve(value)}
    cancel.onclick=()=>finish(false);
    dlg.oncancel=e=>{e.preventDefault();if(!busy)finish(false)};
    next.onclick=async()=>{
      if(busy)return;
      let effort;
      if(review){
        if(!labor.form.reportValidity())return;
        effort=labor.read();
        if(!effort)return;
      }
      lock(true);
      try {
        const batch={numbers:list.value,faxes:fax.value,group:Number(group.value)};
        if(!review){
          if(!list.value.trim()&&!fax.value.trim())throw Error('Enter or upload numbers first.');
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
          status.textContent=data.count+' to assign to service · '+data.faxNew+' to add to customer fax field.';
          effortBox.hidden=false;
          next.textContent=(review.count||review.faxNew)?'Send numbers to Rev & complete':'Verify in Rev & complete';
          status.textContent+=' Enter effort below or select No additional labor.';
          rows.scrollIntoView({block:'start'});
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
