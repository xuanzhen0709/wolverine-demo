"""Independent ports of the public AlphaOpWeightAdj and daily StatsIndex kernels.
Kernel bodies retain the reference arithmetic/order; framework setup is local.
"""
import numpy as np
from scipy.stats import rankdata
from types import SimpleNamespace

class Oputil:
    @staticmethod
    def scaleToBook(x, book):
        total = np.nansum(np.fabs(x))
        if total > 0:
            x[:] *= book / total
    @staticmethod
    def rank(x, method='average'):
        valid = ~np.isnan(x)
        y = x[valid]
        if len(y) == 0:
            return
        x[valid] = .5 if len(y) == 1 else (rankdata(y, method=method)-1)/(len(y)-1)
    @staticmethod
    def truncate(x, maxPercent=.1, maxIter=1):
        for i in range(maxIter):
            long = np.sum(x[x>0]); short = np.sum(x[x<0])
            ix = x > long*maxPercent; x[ix] = long*maxPercent; count = ix.sum()
            ix = x < short*maxPercent; x[ix] = short*maxPercent; count += ix.sum()
            if count == 0:
                return 0
            if i == maxIter-1:
                return -1
        return 0
    @staticmethod
    def median(x, me=1, axis=0):
        result = np.nanmedian(x, axis=axis)
        n = np.sum(~np.isnan(x), axis=axis)
        if x.ndim == 1:
            if n < me:
                result = np.nan
        else:
            result[n < me] = np.nan
        return result

WEIGHT_DEFAULTS = dict(hold=900,buffer=1000,maxPct=.02,minLive=1,minPrice=3.,kcbdemean=False,
                       hump=0.,advpow=.5,bpcoeff=0.,secdiff=1.,liqcut=100.,family='family',
                       univ='TOP2000',group='sector',compo='zz500Compo.compo')
WEIGHT_PARAMETERS = dict(hold=900,buffer=1000,maxPct=.01,hump=0.,advpow=.5,bpcoeff=.8,
                         secdiff=.04,liqcut=.1,univ='TOP2000')
STATS_PARAMETERS = dict(shortIndex=True,indexSize=10e6,maxjump=4.,anndays=242,tax=5.,fee=2.5,
                        slippage=0.,keepHalt=True,maxHaltDays=250,tol=0.,verbose=False)

class AlphaOpWeightAdj:
    def __init__(self,data,parameters=None):
        self.data = data
        for k,v in dict(WEIGHT_DEFAULTS, **(parameters or WEIGHT_PARAMETERS)).items():
            setattr(self,k,v)
        self.cps = data['adj_close']; self.vol = data['adj_volume']
        self.adv20 = data['adv20']; self.cap = data['cap']
        self.family = data[self.family]; self.univ = data[self.univ]
        self.group = data[self.group]; self.compo = data[self.compo]
        self.toteqy_ex = data['WindBalancesheet_Q.TOT_SHRHLDR_EQY_EXCL_MIN_INT']
        self.prealpha = np.full(len(data.codes),np.nan)
    def apply(self, di, alpha):
            n0 = np.sum(~np.isnan(alpha))
            alpha[ ~self.univ[di] ] = np.nan
            alpha[ np.sum(self.vol[di-self.minLive:di]>0, axis=0) != self.minLive ] = np.nan # 20161116
            alpha[ np.nanmean(self.cps[di-5:di], axis=0) < self.minPrice ] = np.nan # 20161118
            if self.kcbdemean:
                alpha[ self.family[di-1] == 3 ] -= np.nanmean(alpha[ self.family[di-1] == 3 ])
                alpha[ self.family[di-1] != 3 ] -= np.nanmean(alpha[ self.family[di-1] != 3 ])
                Oputil.scaleToBook(alpha, 100)
            n1 = np.sum(~np.isnan(alpha))
    
            # ST predict filter
            #alpha[ self.stpred[di-1] == 1 ] = np.nan
            n2 = np.sum(~np.isnan(alpha))
    
            # apply veto
            n3 = np.sum(~np.isnan(alpha))
    
            print('n0/n1/n2/n3: ', n0, n1, n2, n3)
            valid_before_sel = ~np.isnan(alpha)
    
            #grp = np.unique(self.group[di-1])
            #for g in grp:
            #    idx = self.group[di-1] == g
            #    if np.nansum(self.compo[di-1, idx]) < 5:
            #        alpha[ idx ] -= np.nanmean(alpha[idx])
    
            #######################
            # sort & select
            #######################
            idxsort = np.argsort(-1 * alpha) # NAN is treated as inf
            tohold = np.zeros(alpha.size, dtype=int)
            tobuffer = np.zeros(alpha.size, dtype=int)
            spot = self.hold
            for ii in range(self.buffer):
                if not np.isnan(self.prealpha[ idxsort[ii] ]):
                    if spot > 0:
                        tobuffer[ idxsort[ii] ] = 1
                        spot -= 1
            print('stocks updated: ', spot)
            n = 0
            for ii in range(self.hold):
                if n >= spot:
                    break
                if tobuffer[ idxsort[ii] ] == 1:
                    continue
                tohold[ idxsort[ii] ] = 1
                n += 1
    
            idx = (tohold != 1) & (tobuffer != 1)
            alpha[idx] = np.nan
            alpha[ alpha < 0 ] = np.nan # make sure no negative position
    
            # liquidity scaling
            w = np.copy(self.adv20[di - 1])
            alpha[:] *= np.power(w, self.advpow)
    
            # value adj
            if self.bpcoeff > 0. and self.bpcoeff  < 2.:
                bp = self.toteqy_ex[di-20:di] / self.cap[di-20:di]
                #bp = self.totrev[di-20:di] / self.cap[di-20:di]
                #bp = self.rev[di-20:di] / self.cap[di-20:di]
                bp[ ~(self.vol[di-20:di]>0) ] = np.nan
                bp = Oputil.median(bp, me=3)
                #bp = -1 * (self.cps[di-21] / self.cps[di-250] - 1)
                bp[ ~self.univ[di] ] = np.nan
                grp = np.unique(self.group[di-1])
                for g in grp:
                    idx = self.group[di-1] == g
                    tot_g = np.nansum(alpha[idx])
                    bp_g = bp[ idx ]
                    Oputil.rank(bp_g)
                    #x = alpha[idx] * (0.5 + bp_g)
                    x = alpha[idx] * (1 + (bp_g - 0.5) * self.bpcoeff)
                    Oputil.scaleToBook(x, tot_g)
                    alpha[ idx ] = x
    
            # sector adj
            if self.secdiff >= 0. and self.secdiff < 1.:
                Oputil.scaleToBook(alpha, 100)
                grp = np.unique(self.group[di-1])
                for g in grp:
                    idx = self.group[di-1] == g
                    #alpha[idx] /= np.nansum(np.fabs(alpha[idx]))
                    #alpha[idx] *= np.sum(~np.isnan(alpha) & idx) # no good?
                    #alpha[idx] *= np.nansum(self.compo[di-1, idx]) # good recent 3 years
                    if np.nansum(alpha[idx]) > np.nansum(self.compo[di-1, idx]) * (1 + self.secdiff):
                        alpha[idx] /= np.nansum(np.fabs(alpha[idx]))
                        alpha[idx] *= (np.nansum(self.compo[di-1, idx]) * (1 + self.secdiff))
                    if np.nansum(alpha[idx]) < np.nansum(self.compo[di-1, idx]) * (1 - self.secdiff):
                        alpha[idx] /= np.nansum(np.fabs(alpha[idx]))
                        alpha[idx] *= (np.nansum(self.compo[di-1, idx]) * (1 - self.secdiff))
    
            # take care of extreme values
            r = Oputil.truncate(alpha, self.maxPct, 10)
            if r < 0:
                print('*** warning ***: extreme value on %d' % self.data.Dates[di])
    
            # liquidity constrain
            adv_ratio = 50e8 * alpha / np.nansum(alpha) / self.adv20[di-1]
            max_alpha = self.liqcut * self.adv20[di-1] * np.nansum(alpha) / 50e8
            alpha[ adv_ratio > self.liqcut ] = max_alpha[ adv_ratio > self.liqcut ]
    
            # hump
            BOOKSIZE = 100.
            Oputil.scaleToBook(alpha, BOOKSIZE)
            if self.hump > 0: # Note: it will lead to startdate dependency!!!!!
                hump_size = self.hump * BOOKSIZE / np.sum(~np.isnan(alpha))
                #hump_size = self.hump * np.nanmedian(alpha)
                diff = alpha - self.prealpha
                idx_hump = np.fabs(diff) < hump_size
                if np.sum(idx_hump) > 0:
                    freeze = np.nansum(self.prealpha[ idx_hump ])
                    alpha[ idx_hump ] = np.nan
                    Oputil.scaleToBook(alpha, BOOKSIZE - freeze)
                    alpha[ idx_hump ] = self.prealpha[ idx_hump ]
    
            # liquidity check
            pct = 50e8 * alpha / np.nansum(alpha) / self.adv20[di-1]
            idx = pct > 0.2
            if np.sum(idx) > 0:
                print('liquidity constrain: ', self.data.Dates[di], pct[idx], self.data.Instruments[idx])
    
            # check group components
            tot = {}
            cnt = {}
            val = {}
            grp = np.unique(self.family[di-1])
            for g in grp:
                #tot[g] = np.sum((self.family[di-1] == g) & self.univ[di])
                tot[g] = np.sum((self.family[di-1] == g) & valid_before_sel)
                idx = (~np.isnan(alpha)) & (self.family[di-1] == g)
                cnt[g] = np.sum(idx)
                val[g] = np.sum(alpha[idx])
            print('composit %d,' % self.data.Dates[di] + ','.join([ '%d %d %d %.1f' % (g, tot[g], cnt[g], val[g]) for g in grp]))
    
            self.prealpha[:] = alpha[:]
            return

class StatsIndex:
    def __init__(self,data,step,parameters=None):
        self.data = data
        for k,v in dict(STATS_PARAMETERS, **(parameters or {})).items():
            setattr(self,k,v)
        self.alphaNode = SimpleNamespace(alpha=None,children=[object()],alphaId='account_%d'%step)
        self.cps = data.account_prices(step)
        self.ops = self.cps; self.vwap = self.cps; self.trdp = self.cps
        self.adj = data['adjfactor']; self.volume = data['volume']
        self.uplmt = data['upper_limit']; self.lolmt = data['lower_limit']
        self.compo = data[getattr(data, 'compo_key', 'zz500Compo.compo')]; self.index = data.account_indices(step)
        self.tpname = 'account.price'; self.printStats = False; self.dumpPnl = False
        self.oPos = np.full(len(data.codes),np.nan)
        for k in ('cumPnl','cumHldVal','cumTrdVal','ddSum','ddMax','yestlong','yestshrt','mn','var',
                  'cumHaltPnl','cumHaltVal','cumTrdPnl','ret','avg_ret','ddPct','ddMaxPct',
                  'long_value','shrt_value','long_cunt','shrt_cunt','trd_val','hld_val','trd_shr','hld_shr','pnl'):
            setattr(self,k,0.)
        self.num=0; self.ir=np.nan; self.tvr=np.nan
    def calculate(self, di):
            preclose = self.cps[di - 1] * self.adj[di]
            nPos = np.copy(self.alphaNode.alpha)  # stats is not supposed to change alpha vector
            # set booksize
            if len(self.alphaNode.children) != 0:  # combo
                nPos[~(self.volume[di] > 0)] = np.nan  # do not buy halted stocks in any case
                active = np.nansum(self.compo[di - 1, self.volume[di - 1] > 0]) / np.nansum(
                    self.compo[di - 1])  # use delay-1 infomation ?
                if 1 - active < self.tol:
                    active = 1.0
                booksize = self.indexSize * active
                print('booksize: %.1f' % booksize)
                idx_lmt = (self.ops[di] >= self.uplmt[di] - 0.01) | (self.ops[di] <= self.lolmt[di] + 0.01)
                if np.sum(idx_lmt & ~np.isnan(self.oPos)) > 0:
                    print('limit: ', self.data.Instruments[idx_lmt & ~np.isnan(self.oPos)])
                nPos[idx_lmt] = np.nan
                freeze = np.nansum(np.fabs(self.oPos[idx_lmt]))
                Oputil.scaleToBook(nPos, booksize - freeze)  # active part, halted stocks not included
                nPos[idx_lmt] = self.oPos[idx_lmt]
                if self.keepHalt:
                    idx_hlt = ~(self.volume[di] > 0)
                    idx_hlt &= (np.sum(self.volume[di - self.maxHaltDays + 1:di + 1] > 0, axis=0) > 0)  # exclude zombies
                    # if np.sum(idx_hlt & ~np.isnan(self.oPos)) > 0:
                    if di != len(self.data.Dates) - 1 and np.sum(idx_hlt & ~np.isnan(self.oPos)) > 0:
                        print('halt: ', self.data.Instruments[idx_hlt & ~np.isnan(self.oPos)])
                    nPos[idx_hlt] = self.oPos[idx_hlt]
                    book_halt = np.nansum(np.fabs(self.oPos[idx_hlt]))
                    self.cumHaltVal += book_halt
                    print('book_halt: %.1f %.1f %.1f' % (
                        book_halt, self.cumHaltVal, self.cumHaltVal / self.num if self.num > 0 else self.cumHaltVal))
            else:  # single alpha
                book_p = np.nansum(nPos[nPos >= 0])
                book_n = np.fabs(np.nansum(nPos[nPos < 0]))
                idx_hlt = ~(self.volume[di] > 0)
                nPos[idx_hlt] = np.nan
                idx_pos = nPos >= 0
                pos_p = nPos[idx_pos]
                pos_n = nPos[~idx_pos]
                Oputil.scaleToBook(pos_p, book_p)
                Oputil.scaleToBook(pos_n, book_n)
                nPos[idx_pos] = pos_p
                nPos[~idx_pos] = pos_n
                # diff position
            _ret = self.cps[di] / preclose - 1
            _ret[~(self.volume[di] > 0)] = np.nan
            extreme = (_ret > self.maxjump) | (_ret < -1 * self.maxjump / (self.maxjump + 1))
            nPos[extreme] = np.nan  # to replicate XXSim's result for extreme events
            self.oPos[extreme] = np.nan
            today_dollar_weight = np.full(nPos.size, 0.)
            today_dollar_weight[~np.isnan(nPos)] = nPos[~np.isnan(nPos)]
            yesterday_dollar_weight = np.full(nPos.size, 0.)
            yesterday_dollar_weight[~np.isnan(self.oPos)] = self.oPos[~np.isnan(self.oPos)]
            trades = today_dollar_weight - yesterday_dollar_weight
            trades[~(self.volume[di] > 0)] = np.nan  # no pnl for halted stocks; little effects
            trade_price = np.copy(self.trdp[di])
            trade_price[trade_price < 1e-6] = np.nan  # exclude 0, 20150504
            trade_price[trades > 0] *= (1.0 + self.slippage / 10000.)
            trade_price[trades < 0] *= (1.0 - self.slippage / 10000.)
            # value, # of stock and shares
            self.long_value = np.nansum(today_dollar_weight[today_dollar_weight > 0])
            self.long_cunt = np.sum(today_dollar_weight > 0)
            self.shrt_value = np.nansum(today_dollar_weight[today_dollar_weight < 0])
            self.shrt_cunt = np.sum(today_dollar_weight < 0)
            val_t = np.fabs(trades)
            val_h = np.fabs(yesterday_dollar_weight)
            self.trd_val = np.nansum(val_t)
            self.hld_val = np.nansum(val_h)
            self.trd_shr = np.nansum(val_t / preclose)
            self.hld_shr = np.nansum(val_h / preclose)
            # index 
            if self.shortIndex:
                self.shrt_value = -1 * self.indexSize
                self.shrt_cunt += 1  # index on short side
            # pnl
            hp = self.oPos * _ret
            tp = trades * (self.cps[di] / trade_price - 1)
            hld_pnl = np.nansum(hp)
            trd_pnl = np.nansum(tp)
            cost = np.nansum(trades[trades > 0]) * self.fee / 10000. + np.nansum(np.fabs(trades[trades < 0])) * (
                    self.fee + self.tax) / 10000.
            trd_pnl -= cost
            if self.num == 0:  # 20210219: ignore first day's trade pnl
                trd_pnl = 0.
            self.pnl = hld_pnl + trd_pnl
            if self.shortIndex:
                index_pnl = self.yestshrt * (self.index[di] / self.index[di - 1] - 1)
                if not np.isnan(index_pnl):
                    self.pnl += index_pnl
            self.cumPnl += self.pnl
            self.cumTrdPnl += trd_pnl
            self.oPos[:] = nPos[:]  # update position
            # halt pnl:
            haltPnl = np.nansum(tp[(~(self.volume[di - 1] > 0)) & (self.volume[di] > 0)]) + \
                      np.nansum(hp[(~(self.volume[di - 1] > 0)) & (self.volume[di] > 0)])
            self.cumHaltPnl += haltPnl
            if len(self.alphaNode.children) != 0:  # combo
                print('pnl_halt: %.1f %.1f %.2f%%' % (haltPnl, self.cumHaltPnl,
                                                      self.anndays * 100 * self.cumHaltPnl / self.cumHaltVal if self.cumHaltVal > 0 else 0))
            # turnover
            if self.shortIndex:
                self.cumHldVal += self.yestlong
            else:
                self.cumHldVal += self.yestlong - self.yestshrt
            self.cumTrdVal += self.trd_val
            self.tvr = np.inf
            if self.num > 0 and self.cumHldVal > 0: self.tvr = self.cumTrdVal / self.cumHldVal
            # drawdown
            self.ddSum += self.pnl
            if self.ddSum > 0: self.ddSum = 0
            if self.ddSum < self.ddMax: self.ddMax = self.ddSum
            self.ddPct = np.nan
            if self.num > 0 and self.cumHldVal > 0:
                self.ddPct = self.ddSum / (self.cumHldVal / self.num / 2.)  # percent of long side
            self.ddMaxPct = np.nan
            if self.num > 0 and self.cumHldVal > 0:
                self.ddMaxPct = self.ddMax / (self.cumHldVal / self.num / 2.)  # percent of long side
            if self.shortIndex:
                self.ddPct /= 2
                self.ddMaxPct /= 2
            # ret & ir
            self.ret = 0.
            if self.shortIndex:
                if self.num > 0 and self.yestlong > 0:
                    self.ret = self.pnl / self.yestlong  # percentage of long side
            else:
                if self.num > 0 and self.yestlong - self.yestshrt > 0:
                    self.ret = 2 * self.pnl / (self.yestlong - self.yestshrt)
            if not np.isnan(self.ret):
                self.num += 1
                self.var = self.var + self.mn * self.mn * (self.num - 1) / self.num \
                           - 2 * self.ret * self.mn * (self.num - 1) / self.num \
                           + self.ret * self.ret * (self.num - 1) / self.num
                self.mn = self.mn * (self.num - 1) / self.num + self.ret / self.num
            self.avg_ret = self.mn * self.anndays
            self.ir = np.nan
            if self.num > 1: self.ir = self.mn / np.sqrt(self.var / (self.num - 1))
    
            self.yestlong = self.long_value
            self.yestshrt = self.shrt_value
    
            if len(self.alphaNode.children) > 0 and (self.tpname != 'close' or self.fee > 0 or self.tax > 0):
                print('%d cumulative trade pnl: %.1f' % (self.data.Dates[di], self.cumTrdPnl))
    
            # screen output
            if self.printStats:
                print('%8d%32s%12d x %-10d %-5s x %5s %10d %10d %12d %7.3f %7.3f %7.3f %10.3f' % (
                    self.data.Dates[di], self.alphaNode.alphaId, int(self.long_value),
                    int(self.shrt_value), self.long_cunt, self.shrt_cunt,
                    int(self.trd_shr), int(self.pnl), int(self.cumPnl), self.tvr,
                    self.avg_ret, self.ddMaxPct, self.ir))
    
            # pnl file
            # format: date pnl long short return heldvalue tradevalue heldshares tradedshares longcount shortcount
            if self.dumpPnl:
                pnlLine = '%d %f %f %f %f %f %f %f %f %d %d\n' % (
                    self.data.Dates[di], self.pnl, self.long_value, self.shrt_value, self.ret, self.hld_val, self.trd_val,
                    self.hld_shr, self.trd_shr, self.long_cunt, self.shrt_cunt)
                self.output.write(pnlLine)
            return
