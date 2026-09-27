/* Read-only tax presentation. No changes to balances or payment records. */
window.TaxReports = (() => {
  const esc = value => String(value ?? '').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const usd = n => '$'+Number(n||0).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
  const date = value => {
    if(!value)return 'Not recorded';
    const text=String(value),iso=text.includes('T')?text:text.replace(' ','T');
    const d=new Date(iso.length===10?iso+'T00:00:00Z':/[Zz]|[+-]\d\d:\d\d$/.test(iso)?iso:iso+'Z');
    return Number.isNaN(d.getTime())?text:d.toLocaleDateString('en-US',{year:'numeric',month:'short',day:'numeric',timeZone:'UTC'});
  };
  function style(){
    if(document.getElementById('tax-report-style'))return;
    const el=document.createElement('style');el.id='tax-report-style';
    el.textContent=`.tax-report{color:var(--cream);font-size:.9rem;line-height:1.55;min-width:0}.tax-report h3{font-size:1.1rem;color:var(--gold-light);margin:20px 0 10px}.tax-report .tr-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:12px 0}.tax-report .tr-stat{padding:14px;border:1px solid var(--border);border-radius:5px;min-width:0}.tax-report .tr-stat span{display:block;color:var(--muted);font-size:.78rem}.tax-report .tr-stat strong{font-size:1.2rem;overflow-wrap:anywhere}.tax-report .tr-pair{display:flex;justify-content:space-between;gap:16px;padding:7px 0;border-bottom:1px solid var(--border)}.tax-report .tr-pair span:first-child{min-width:0;overflow-wrap:anywhere}.tax-report .tr-pair span:last-child{white-space:nowrap}.tax-report .tr-two{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:24px}.tax-report .tr-note{color:var(--muted);margin:10px 0;font-size:.8rem}.tax-report .tr-controls{display:flex;gap:12px;flex-wrap:wrap;align-items:end;margin:16px 0}.tax-report label{display:flex;flex-direction:column;gap:5px;font-size:.8rem;flex:1;min-width:135px}.tax-report input,.tax-report select,.tax-report button{font:inherit;color:var(--cream);background:var(--navy,#0a0e1a);border:1px solid var(--border);border-radius:4px;padding:9px;max-width:100%;margin:0}.tax-report button{cursor:pointer}.tax-report .tr-scroll{overflow-x:auto;max-width:100%}.tax-report table{width:100%;border-collapse:collapse}.tax-report th,.tax-report td{padding:10px;text-align:left;border-bottom:1px solid var(--border);font-size:.82rem;vertical-align:top}.tax-report th{color:var(--gold-light)}.tax-report summary{cursor:pointer;color:var(--gold-light)}.tax-report pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:8px 0;max-width:360px}.tax-report a{color:var(--gold-light)}.tax-report .tr-bar-row{display:grid;grid-template-columns:80px 1fr 105px;gap:10px;align-items:center;font-size:.8rem;margin:8px 0}.tax-report .tr-bar{height:10px;background:var(--gold);border-radius:2px}.tax-report .tr-number{font-variant-numeric:tabular-nums;text-align:right}.tax-report .tr-details{min-width:140px}@media(max-width:440px){.tax-report .tr-two{grid-template-columns:1fr}.tax-report .tr-bar-row{grid-template-columns:65px 1fr 90px;gap:6px}.tax-report .tr-grid{grid-template-columns:1fr 1fr}.tax-report .tr-stat{padding:10px}}`;
    document.head.append(el);
  }
  const stat=(label,value)=>'<div class="tr-stat"><span>'+esc(label)+'</span><strong>'+esc(value)+'</strong></div>';
  const pair=(label,value)=>'<div class="tr-pair"><span>'+esc(label)+'</span><span>'+esc(value)+'</span></div>';
  function summary(s){
    style();if(!s)return '';
    return '<section class="tax-report" aria-label="Tax balance and calculation">'
      +'<div class="tr-note">As of '+esc(date(s.as_of))+'</div><div class="tr-grid">'
      +stat('Recorded unpaid taxes',usd(s.principal))+stat('Calculated late fee',usd(s.late_fee))
      +stat('Total currently due',usd(s.total_due))+stat('Last recorded payment',date(s.last_paid))+'</div>'
      +'<div class="tr-note">Late-fee rate: '+esc(s.fee_pct)+'%. '+(s.last_paid?esc(s.days_since_payment)+' days since the recorded payment date.':'No last-payment date is recorded; overdue age cannot be established.')+'</div>'
      +'<details><summary>How the current monthly balance is calculated</summary><div class="tr-two"><div><h3>Benefits before the multiplier</h3>'
      +s.benefits.map(i=>pair(i.label,usd(i.amount))).join('')+pair('Gross benefits',usd(s.gross_benefits))
      +pair('Budget multiplier',(s.multiplier*100).toFixed(2)+'%')+pair('Benefits after multiplier',usd(s.adjusted_benefits))+'</div>'
      +'<div><h3>Taxes deducted in full</h3>'+s.taxes.map(i=>pair(i.label,usd(i.amount))).join('')+pair('Total monthly taxes',usd(s.monthly_taxes))+'</div></div>'
      +'<h3>'+usd(s.gross_benefits)+' × '+(s.multiplier*100).toFixed(2)+'% − '+usd(s.monthly_taxes)+'</h3>'
      +pair(s.monthly_balance<0?'Current monthly tax estimate':'Current monthly benefit estimate',usd(Math.abs(s.monthly_balance)))
      +'<p class="tr-note">This is the current monthly estimate, not an additional charge. The recorded unpaid balance may cover earlier periods; its month-by-month accrual history is not available in these records. Separate project payments do not reduce the community-tax balance shown here.</p></details></section>';
  }
  function mount(root,d){
    style();const payments=d.payments||[];
    root.innerHTML='<div class="tax-report">'+summary(d.summary)
      +'<h3>Tax receipts</h3><div class="tr-controls">'
      +'<label>From<input type="date" data-from></label><label>Through<input type="date" data-to></label>'
      +'<label>Payment type<select data-type><option value="all">All payments</option><option value="tax">Community tax</option><option value="project">Project payments</option></select></label>'
      +'<label>Search<input type="search" data-search placeholder="Receipt, transaction, notes"></label>'
      +'<button type="button" data-csv>Download CSV</button></div><div data-output aria-live="polite"></div></div>';
    let filtered=[];
    const field=name=>root.querySelector('[data-'+name+']');
    function render(){
      const start=field('from').value,end=field('to').value,type=field('type').value,q=field('search').value.trim().toLowerCase();
      if(start&&end&&start>end){filtered=[];field('output').textContent='The start date must be before the end date.';return;}
      filtered=payments.filter(p=>{
        const day=String(p.paid_at||'').slice(0,10),project=Number(p.is_project)===1;
        return (!start||day>=start)&&(!end||day<=end)&&(type==='all'||(type==='project')===project)
          &&(!q||[p.receipt_id,p.txhash,p.notes,p.project_id].join(' ').toLowerCase().includes(q));
      }).sort((a,b)=>String(b.paid_at||'').localeCompare(String(a.paid_at||''))||Number(b.id)-Number(a.id));
      const sum=xs=>xs.reduce((s,p)=>s+Math.round(Number(p.amount_usd||0)*100),0)/100;
      let h='<div class="tr-note">Showing '+filtered.length+' of '+payments.length+' recorded receipts'+(start||end?' · '+esc(start||'earliest')+' through '+esc(end||'latest'):' · all dates')+'</div><div class="tr-grid">'
        +stat('Community tax recorded',usd(sum(filtered.filter(p=>!Number(p.is_project)))))
        +stat('Project payments recorded',usd(sum(filtered.filter(p=>Number(p.is_project)))))
        +stat('Total recorded',usd(sum(filtered)))+stat('Receipt count',filtered.length)+'</div>';
      h+='<p class="tr-note">These are recorded receipts. A transaction ID links to supporting evidence; its presence alone does not establish blockchain confirmation. USD totals use the amounts recorded at payment time.</p>';
      const months={};filtered.forEach(p=>{const k=String(p.paid_at||'').slice(0,7);if(/^\d{4}-\d{2}$/.test(k))months[k]=(months[k]||0)+Math.round(Number(p.amount_usd||0)*100);});
      const keys=Object.keys(months).sort().slice(-12),max=Math.max(1,...keys.map(k=>months[k]));
      if(keys.length)h+='<h3>Monthly recorded payments</h3><div class="tr-note">Most recent 12 months with matching receipts; months without records are not shown.</div>'+keys.map(k=>'<div class="tr-bar-row"><span>'+esc(k)+'</span><div aria-hidden="true"><div class="tr-bar" style="width:'+Math.max(0,months[k]/max*100)+'%"></div></div><span class="tr-number">'+usd(months[k]/100)+'</span></div>').join('');
      h+='<h3>Individual receipts</h3>';
      if(!filtered.length)h+='<p>No receipts match these filters.</p>';
      else h+='<div class="tr-scroll"><table><thead><tr><th>Date</th><th>Type</th><th>USD</th><th>BCH</th><th>Receipt details</th></tr></thead><tbody>'
        +filtered.map(p=>'<tr><td>'+esc(date(p.paid_at))+'</td><td>'+(Number(p.is_project)?'Project'+(p.project_id?' #'+esc(p.project_id):''):'Community tax')+'</td><td class="tr-number">'+usd(p.amount_usd)+'</td><td class="tr-number">'+Number(p.amount_bch||0).toFixed(8)+'</td><td class="tr-details"><details><summary>'+esc(p.receipt_id||'Record #'+p.id)+'</summary>'
          +'<pre>Receipt: '+esc(p.receipt_id||'Not recorded')+'\nRecorded: '+esc(p.paid_at||'Not recorded')+'\nTransaction: '+esc(p.txhash||'Not recorded')+'\nNotes: '+esc(p.notes||'None')+'</pre>'
          +(/^[a-fA-F0-9]{64}$/.test(p.txhash||'')?'<a target="_blank" rel="noopener noreferrer" href="https://bchexplorer.cash/tx/'+p.txhash+'">View transaction</a>':'')+'</details></td></tr>').join('')+'</tbody></table></div>';
      field('output').innerHTML=h;
    }
    ['from','to','type'].forEach(n=>field(n).addEventListener('change',render));field('search').addEventListener('input',render);
    field('csv').onclick=()=>{
      const cell=v=>'"'+String(v??'').replace(/^[=+@\-\t\r]/,"'$&").replace(/"/g,'""')+'"';
      const rows=[['Record','Receipt','Recorded at','Type','Project','USD','BCH','Transaction','Notes'],...filtered.map(p=>[p.id,p.receipt_id,p.paid_at,Number(p.is_project)?'Project':'Community tax',p.project_id,p.amount_usd,Number(p.amount_bch||0).toFixed(8),p.txhash,p.notes])];
      const url=URL.createObjectURL(new Blob(['\uFEFF'+rows.map(r=>r.map(cell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
      const a=document.createElement('a');a.href=url;a.download='tax-receipts-res-'+Number(d.resId)+'-'+new Date().toISOString().slice(0,10)+'.csv';a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    };
    render();
  }
  return {summary,mount};
})();
