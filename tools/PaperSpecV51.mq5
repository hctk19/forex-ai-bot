void OnStart(){
  if(AccountInfoInteger(ACCOUNT_TRADE_MODE)!=ACCOUNT_TRADE_MODE_DEMO ||
     (AccountInfoString(ACCOUNT_SERVER)!="IG-DEMO" && AccountInfoString(ACCOUNT_SERVER)!="IG-Demo")) return;
  string names[]={"EURUSD","GBPUSD","USDJPY","USDCHF","USDCAD","AUDUSD","NZDUSD","EURJPY","GBPJPY","AUDJPY","NZDJPY","CADJPY","CHFJPY","EURGBP","EURAUD","EURCAD","EURCHF","EURNZD","GBPAUD","GBPCAD","GBPCHF","GBPNZD","AUDCAD","AUDCHF","AUDNZD","NZDCAD","NZDCHF","CADCHF","USDNOK","USDSEK","EURSEK","EURNOK","GBPSEK","XAUUSD","XAGUSD","USOIL","UKOIL","NATGAS","NAS100","SPX500","US30","GER40","FRA40","EUSTX50","FTSE100","JPN225","HK50","AUS200"};
  int h=FileOpen("PaperSpecV51.csv",FILE_WRITE|FILE_CSV|FILE_ANSI,';');
  if(h==INVALID_HANDLE)return;
  FileWrite(h,"symbol","accountCcy","profitCcy","tick","loss","profit","minimum","step","size","bid","ask","mode","connected");
  for(int i=0;i<ArraySize(names);i++){
    string s=names[i]; bool active=(bool)SymbolInfoInteger(s,SYMBOL_SELECT);
    if(!active && !SymbolSelect(s,true))continue;
    for(int j=0;j<10 && !SymbolIsSynchronized(s);j++)Sleep(100);
    if(!SymbolIsSynchronized(s)){ if(!active)SymbolSelect(s,false); continue; }
    FileWrite(h,s,AccountInfoString(ACCOUNT_CURRENCY),SymbolInfoString(s,SYMBOL_CURRENCY_PROFIT),
      SymbolInfoDouble(s,SYMBOL_TRADE_TICK_SIZE),SymbolInfoDouble(s,SYMBOL_TRADE_TICK_VALUE_LOSS),
      SymbolInfoDouble(s,SYMBOL_TRADE_TICK_VALUE_PROFIT),SymbolInfoDouble(s,SYMBOL_VOLUME_MIN),
      SymbolInfoDouble(s,SYMBOL_VOLUME_STEP),SymbolInfoDouble(s,SYMBOL_TRADE_CONTRACT_SIZE),
      SymbolInfoDouble(s,SYMBOL_BID),SymbolInfoDouble(s,SYMBOL_ASK),SymbolInfoInteger(s,SYMBOL_TRADE_CALC_MODE),
      TerminalInfoInteger(TERMINAL_CONNECTED));
    if(!active)SymbolSelect(s,false);
  }
  FileClose(h);
}