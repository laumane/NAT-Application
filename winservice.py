"""Windows service wrapper for the NAT relay.

Requires pywin32:  pip install pywin32

The service reads its configuration from the file pointed to by the
NAT_RELAY_CONFIG environment variable, or from nat_relay.json located next
to this script.

Install:      python winservice.py --startup auto install
Start:        python winservice.py start
Stop:         python winservice.py stop
Remove:       python winservice.py remove
Debug (console run): python winservice.py debug
"""

import os
import sys
import threading

import servicemanager
import win32event
import win32service
import win32serviceutil

from nat_relay import RelayError, load_config, resolve_config, run_until_stop


class NatRelayService(win32serviceutil.ServiceFramework):
    _svc_name_ = "NatRelay"
    _svc_display_name_ = "NAT Relay (UDP/TCP)"
    _svc_description_ = (
        "Relais UDP/TCP entre deux interfaces locales avec reecriture de "
        "l'IP source (NAT).")

    def __init__(self, args):
        super().__init__(args)
        self.stop_event = win32event.CreateEvent(None, 0, 0, None)
        self.internal_stop = threading.Event()

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_event)
        self.internal_stop.set()

    def SvcDoRun(self):
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE,
            servicemanager.PYS_SERVICE_STARTED,
            (self._svc_name_, ""))
        try:
            config = resolve_config(type("Args", (), {"config": None})())
        except RelayError as exc:
            servicemanager.LogErrorMsg(f"NatRelay : configuration invalide : {exc}")
            self.ReportServiceStatus(win32service.SERVICE_STOPPED)
            return
        try:
            run_until_stop(config, self.internal_stop)
        except RelayError as exc:
            servicemanager.LogErrorMsg(f"NatRelay : {exc}")
        self.ReportServiceStatus(win32service.SERVICE_STOPPED)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(NatRelayService)
        servicemanager.StartServiceCtrlDispatcher()
    else:
        win32serviceutil.HandleCommandLine(NatRelayService)
