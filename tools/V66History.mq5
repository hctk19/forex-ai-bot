void OnStart(){
  if(AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_DEMO ||
     (AccountInfoString(ACCOUNT_SERVER)!="IG-DEMO" && AccountInfoString(ACCOUNT_SERVER)!="IG-Demo")) return;
  string names[]={"EURUSD","GBPUSD","USDJPY","USDCHF","USDCAD","AUDUSD","NZDUSD","EURJPY","GBPJPY","AUDJPY","NZDJPY","CADJPY","CHFJPY","EURGBP","EURAUD","EURCAD","EURCHF","EURNZD","GBPAUD","GBPCAD","GBPCHF","GBPNZD","AUDCAD","AUDCHF","AUDNZD","NZDCAD","NZDCHF","CADCHF","USDNOK","USDSEK","EURSEK","EURNOK","GBPSEK","XAUUSD","XAGUSD","USOIL","UKOIL","NATGAS","NAS100","SPX500","US30","GER40","FRA40","EUSTX50","FTSE100","JPN225","HK50","AUS200"};
  if(!TerminalInfoInteger(TERMINAL_CONNECTED))return;
  datetime until=TimeCurrent()-300;
  for(int i=0;i<ArraySize(names) && !IsStopped();i++){
    string s=names[i];
    bool active=(bool)SymbolInfoInteger(s,SYMBOL_SELECT);
    if(!active && !SymbolSelect(s,true))continue;
    double point=SymbolInfoDouble(s,SYMBOL_POINT);
    int h=FileOpen("V66\\"+s+"_"+IntegerToString((long)until)+".txt",FILE_WRITE|FILE_CSV|FILE_ANSI,';');
    if(h!=INVALID_HANDLE){
      FileWrite(h,"server","open","high","low","close","spread");
      MqlRates bars[];
      int total=0;
      for(datetime t=until-1826*86400;t<=until && !IsStopped();t+=28*86400){
        datetime stop=(datetime)MathMin((double)until,(double)(t+28*86400-1));
        int n=CopyRates(s,PERIOD_M5,t,stop,bars);
        if(n<=0)Print("V66 missing ",s," ",TimeToString(t)," ",GetLastError());
        for(int j=0;j<n;j++){
          FileWrite(h,TimeToString(bars[j].time),bars[j].open,bars[j].high,bars[j].low,bars[j].close,bars[j].spread*point);
          total++;
        }
      }
      FileClose(h);
      Print("V66 ",s," rows ",total);
    }
    if(!active)SymbolSelect(s,false);
  }
}
