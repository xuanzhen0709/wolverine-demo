"""Standalone AlphaOpWeightAdj + StatsIndex, eight daily rebalance accounts."""
import os
import sys
sys.dont_write_bytecode=True
os.environ['PYTHONDONTWRITEBYTECODE']='1'
# Each account is a CPU task; avoid BLAS thread pools in every process.
for thread_variable in ('OPENBLAS_NUM_THREADS','MKL_NUM_THREADS','OMP_NUM_THREADS',
                        'VECLIB_MAXIMUM_THREADS','NUMEXPR_NUM_THREADS'):
    os.environ[thread_variable]='1'
import argparse
import contextlib
import hashlib
import json
import multiprocessing
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
import numpy as np
import pandas as pd
from algorithms import AlphaOpWeightAdj, StatsIndex, Oputil, WEIGHT_DEFAULTS, WEIGHT_PARAMETERS, STATS_PARAMETERS
from native_data import NativeData

TAGS=(600,1200,1800,2401,3001,3601,4201,4821)
SIGNALS=('10:00','10:30','11:00','13:00','13:30','14:00','14:30','15:01')
TIMES=('10:01','10:31','11:01','13:01','13:31','14:01','14:31','close')
ROOT=Path('/mnt/nas-intern/homes/zxuan/wolverine-demo/codex/single_factor_weightadj_backtest')
PNL_COLUMNS=('date','pnl','long','short','return','heldvalue','tradevalue','heldshares','tradedshares','longcount','shortcount')

def write_json(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=True)+'\n')

def load_factor(file,data,column,direction):
    frame=pd.read_parquet(file)
    assert frame.date.eq(int(file.stem)).all()
    if column is None:
        columns=set(frame.columns)-{'date','secID','timeTag'}
        assert len(columns)==1, 'Use --factor-col for multiple factor columns.'
        column=columns.pop()
    assert not frame.duplicated(['secID','timeTag']).any()
    assert set(frame.timeTag.astype(int))=={0,*TAGS}
    frame=frame[frame.timeTag.isin(TAGS)].copy()
    frame['code']=(frame.secID.astype('int64')%1000000).astype(str).str.zfill(6)
    assert not frame.duplicated(['code','timeTag']).any()
    pivot=frame.pivot(index='timeTag',columns='code',values=column).reindex(TAGS)
    values=pivot.reindex(columns=data.codes).to_numpy(float)*direction
    assert not np.isinf(values).any()
    audit={'date':int(file.stem),'source_stocks':len(pivot.columns),'native_stocks':len(data.codes),
           'matched_stocks':len(set(data.codes).intersection(pivot.columns)),
           'unmapped_codes':sorted(set(pivot.columns)-set(data.codes)),
           'finite_per_account':np.isfinite(values).sum(axis=1).tolist()}
    return values,column,audit

def metrics(frame):
    r=frame['return'].to_numpy(float)
    sd=float(np.std(r,ddof=1)) if len(r)>1 else np.nan
    daily_ir=float(np.mean(r)/sd) if sd>0 else np.nan
    cumulative=np.r_[0,np.cumsum(r)]
    held=float(frame.heldvalue.sum()); traded=float(frame.tradevalue.sum())
    return dict(days=len(r),annualized_mean=float(np.mean(r)*242),annualized_volatility=sd*np.sqrt(242),
                daily_ir=daily_ir,sharpe=daily_ir*np.sqrt(242),cumulative_simple_return=float(r.sum()),
                max_drawdown_simple=float(np.max(np.maximum.accumulate(cumulative)-cumulative)),
                win_rate=float(np.mean(r>0)),turnover_two_sided=traded/held if held>0 else np.nan,
                pnl=float(frame.pnl.sum()))

def aggregate(detail,dates):
    assert set(detail.account)==set(range(1,9))
    for _,f in detail.groupby('account'):
        assert f.date.tolist()==list(dates)
    returns=detail.pivot(index='date',columns='account',values='return')
    assert returns.shape==(len(dates),8) and np.isfinite(returns).all().all()
    columns=('pnl','long','short','return','heldvalue','tradevalue','heldshares','tradedshares','longcount','shortcount')
    average=detail.groupby('date',sort=True)[list(columns)].mean().reset_index()
    average['return_cumsum']=average['return'].cumsum()
    average['initialization_row']=np.arange(len(average))==0
    return average

def run_account(task, data=None):
    """Run one account's entire ordered history in one process."""
    started=time.perf_counter()
    step=task['account']
    output=Path(task['output'])
    dates=task['dates']
    if data is None:
        data=NativeData(dates[0],dates[-1],backdays=900,benchmark=task.get('universe') or 'zz500')
    signal_root=Path(task.get('signal_root',output))
    np.testing.assert_array_equal(data.codes,np.load(signal_root/'signal_codes.npy'))
    signals=np.load(signal_root/'signals.npy',mmap_mode='r')
    date_to_di={int(d):i for i,d in enumerate(data.dates)}
    pool = {'hs300':'HS300','zz500':'ZZ500','zz1000':'ZZ1000'}.get(task.get('universe'))
    parameters = dict(WEIGHT_PARAMETERS,univ=pool,compo=data.compo_key) if pool else None
    op=AlphaOpWeightAdj(data,parameters)
    st=StatsIndex(data,step)
    rows=[]
    log_path=output/'logs'/('account_%d.log'%step)
    with log_path.open('w') as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        for row_index,date in enumerate(dates):
            di=date_to_di[date]
            data.set_day(di)
            alpha=signals[row_index,step-1].copy()
            alpha[~data[pool or 'TOP3000'][di]]=np.nan
            Oputil.scaleToBook(alpha,20e6)
            alpha[~data['ALL'][di]]=np.nan
            op.apply(di,alpha)
            Oputil.scaleToBook(alpha,20e6)
            st.alphaNode.alpha=alpha
            st.calculate(di)
            assert np.isfinite(st.pnl) and np.isfinite(st.ret), (date,step)
            row=dict(zip(PNL_COLUMNS,(date,st.pnl,st.long_value,st.shrt_value,st.ret,st.hld_val,st.trd_val,
                                      st.hld_shr,st.trd_shr,st.long_cunt,st.shrt_cunt)))
            row.update(account=step,timeTag=TAGS[step-1],signal_time=SIGNALS[step-1],
                       rebalance_time=TIMES[step-1],valuation_time=TIMES[step-1],
                       native_cumulative_pnl=st.cumPnl,native_ir=st.ir,native_turnover=st.tvr)
            rows.append(row)
            if task['dump_weights']:
                folder=output/'weights'/('account_%d'%step)
                folder.mkdir(parents=True,exist_ok=True)
                np.savez_compressed(folder/(str(date)+'.npz'),codes=data.codes,target=op.prealpha,actual=st.oPos)
            print('COMPLETED_DAY',date,flush=True)
    np.savez_compressed(output/'final_state'/('account_%d.npz'%step),
                        codes=data.codes,prealpha=op.prealpha,actual=st.oPos)
    loaded=[name for name in sys.modules if name=='alphasim' or name.startswith('alphasim.')]
    assert not loaded, 'Standalone process must not import alphasim.'
    return {'account':step,'rows':rows,'pid':os.getpid(),
            'elapsed_seconds':time.perf_counter()-started,'alphasim_modules_loaded':loaded}


def execute_accounts(tasks, workers, data=None):
    if workers==1:
        return [run_account(task,data) for task in tasks]
    with ProcessPoolExecutor(max_workers=workers,mp_context=multiprocessing.get_context('spawn')) as pool:
        futures=[pool.submit(run_account,task) for task in tasks]
        return [future.result() for future in as_completed(futures)]


def run(args):
    started=time.perf_counter()
    assert args.output is not None
    args.output.mkdir(parents=True,exist_ok=True)
    assert not (args.output/'account_daily.parquet').exists(), 'Choose a fresh --output.'
    files=sorted(f for f in args.factor_dir.glob('*.parquet') if args.start<=int(f.stem)<=args.end)
    assert files, 'No selected factor daily parquet.'
    data=NativeData(int(files[0].stem),int(files[-1].stem),backdays=900,benchmark=args.universe or 'zz500')
    data.validate(args.output/'native_data_validation.json')
    dates=[int(f.stem) for f in files]
    expected=[int(d) for d in data.dates if dates[0]<=int(d)<=dates[-1]]
    assert dates==expected, 'Factor files must cover all native trading days.'
    manifest={'status':'running','factor_dir':str(args.factor_dir),'factor_column':args.factor_col,
              'dates':dates,'direction':args.direction,'data_source':'alphasim read-only native caches',
              'runtime':'standalone Python; no alphasim imports, engine, or solver',
              'universe':args.universe or 'legacy_TOP2000','benchmark':args.universe or 'zz500',
              'workers':args.workers,'parallel_unit':'complete account history',
              'signal_cache':str(args.output/'signals.npy'),
              'multiprocessing_start_method':'spawn' if args.workers>1 else None,
              'blas_threads_per_process':1,
              'weight_parameters':dict(WEIGHT_DEFAULTS,**dict(WEIGHT_PARAMETERS,**({'univ':{'hs300':'HS300','zz500':'ZZ500','zz1000':'ZZ1000'}[args.universe],'compo':data.compo_key} if args.universe else {}))),'stats_parameters':STATS_PARAMETERS,
              'sources':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in [Path('/data/alphasim_ex/source_ref/op_weight_adj.py'),Path('/data/alphasim_ex/source_ref/StatsIndex.py'),Path('/data/alphasim_ex/source_ref/Oputil.py'),Path('/data/alphasim_ex/intra_ex/intra_exec/cfg_maintain_weight.xml')]},
              'backdays':900,'booksize':20e6,'accounts':[dict(account=i+1,timeTag=t,signal_time=s,rebalance_time=x,valuation_time=x)
                                         for i,(t,s,x) in enumerate(zip(TAGS,SIGNALS,TIMES))],
              'terminal':'No forced liquidation; final newly rebalanced target future holding return remains pending.',
              'initialization':'Original StatsIndex first-day trade PnL including costs is ignored.'}
    write_json(args.output/'manifest.json',manifest)
    # Raw aligned factors are independent of the selected index membership.
    signal_root=args.signal_cache_from or args.output
    if args.signal_cache_from is not None:
        source=json.loads((signal_root/'manifest.json').read_text())
        assert source['status']=='completed' and source['dates']==dates
        assert source['factor_dir']==str(args.factor_dir) and source['direction']==args.direction
        assert args.factor_col is None or args.factor_col==source['factor_column']
        np.testing.assert_array_equal(data.codes,np.load(signal_root/'signal_codes.npy'))
        assert np.load(signal_root/'signals.npy',mmap_mode='r').shape==(len(files),8,len(data.codes))
        manifest['factor_column']=source['factor_column']
        write_json(args.output/'factor_alignment.json',json.loads((signal_root/'factor_alignment.json').read_text()))
    else:
        signals=np.lib.format.open_memmap(args.output/'signals.npy',mode='w+',dtype='float64',
                                         shape=(len(files),8,len(data.codes)))
        audit=[]
        column=args.factor_col
        for index,file in enumerate(files):
            signals[index],column,alignment=load_factor(file,data,column,args.direction)
            audit.append(alignment)
        signals.flush()
        del signals
        np.save(args.output/'signal_codes.npy',data.codes)
        write_json(args.output/'factor_alignment.json',audit)
        manifest['factor_column']=column
    manifest['signal_cache']=str(signal_root/'signals.npy')
    write_json(args.output/'manifest.json',manifest)
    (args.output/'logs').mkdir(exist_ok=True)
    (args.output/'final_state').mkdir(exist_ok=True)
    tasks=[dict(account=step,output=str(args.output),dates=dates,dump_weights=args.dump_weights,universe=args.universe,signal_root=str(signal_root))
           for step in range(1,9)]
    results=execute_accounts(tasks,args.workers,data if args.workers==1 else None)
    detail=pd.DataFrame([row for result in results for row in result['rows']])
    detail=detail.sort_values(['account','date']).reset_index(drop=True)
    average=aggregate(detail,dates)
    detail.to_parquet(args.output/'account_daily.parquet',index=False)
    average.to_parquet(args.output/'average_daily.parquet',index=False)
    average.to_csv(args.output/'average_daily.csv',index=False)
    summaries={str(k):metrics(f) for k,f in detail.groupby('account')}
    summary={'accounts':summaries,'equal_weight_average':metrics(average),'annualization':242,
             'standard_deviation_ddof':1,'initialization_included':True,'terminal':manifest['terminal']}
    write_json(args.output/'summary.json',summary)
    loaded=[name for name in sys.modules if name=='alphasim' or name.startswith('alphasim.')]
    assert not loaded, 'Standalone process must not import alphasim.'
    manifest.update(status='completed',output_rows=len(detail),alphasim_modules_loaded=loaded,
                    elapsed_seconds=time.perf_counter()-started,
                    account_execution=[{k:v for k,v in result.items() if k!='rows'}
                                       for result in sorted(results,key=lambda x:x['account'])])
    write_json(args.output/'manifest.json',manifest)
    with (args.output/'execution.log').open('w') as log:
        for account in manifest['account_execution']:
            log.write(json.dumps(account)+'\n')
    print(json.dumps(summary['equal_weight_average'],ensure_ascii=False,indent=2))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--factor-dir',type=Path,required=True)
    p.add_argument('--factor-col')
    p.add_argument('--start',type=int,default=20230103)
    p.add_argument('--end',type=int,default=20261030)
    p.add_argument('--direction',type=int,choices=(-1,1),default=1)
    p.add_argument('--output',type=Path,default=ROOT/'run')
    p.add_argument('--dump-weights',action='store_true')
    p.add_argument('--signal-cache-from',type=Path,help='Reuse aligned raw signals from a completed run with identical factor, dates, direction and instrument axis.')
    p.add_argument('--universe',choices=('hs300','zz500','zz1000'),
                   help='Restrict selection to this native index membership and use its benchmark; omitted keeps the legacy TOP2000/ZZ500 setup.')
    p.add_argument('--workers',type=int,choices=range(1,9),default=1,
                   help='Independent account processes (1-8); default: 1.')
    args=p.parse_args()
    try:
        run(args)
    except Exception as error:
        manifest_file=args.output/'manifest.json'
        if manifest_file.exists():
            manifest=json.loads(manifest_file.read_text())
            if manifest.get('status')=='running':
                manifest.update(status='failed',error_type=type(error).__name__,error=str(error))
                write_json(manifest_file,manifest)
        raise
if __name__=='__main__':
    main()
