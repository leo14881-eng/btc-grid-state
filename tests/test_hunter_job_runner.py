import datetime as dt
import os
import pathlib
import tempfile
import unittest
import time
import signal
import subprocess
import sys
from unittest.mock import patch
from scripts import hunter_job_runner as runner
from scripts import hunter_runtime_gate as gate


class RuntimeGateTests(unittest.TestCase):
 def test_watchdog_dispatched_discovery_bypasses_recent_vultr_skip(self):
  now=dt.datetime(2026,10,6,tzinfo=dt.timezone.utc)
  health={"schema":"hunter_runtime_job_health_v1","job":"discovery","status":"SUCCESS",
          "source":"VULTR_SYSTEMD","main_readback_verified":True,"scan_generation_id":"g",
          "completed_at_utc":(now-dt.timedelta(minutes=75)).isoformat(),"real_trading_enabled":False,
          "capital_authority":"NONE_SHADOW_ONLY"}
  config={"primary_jobs":{"discovery":True,"research":True}}
  # 75 minutes: watchdog already calls it stale (>70) but the 90-minute skip holds.
  self.assertFalse(gate.should_run("discovery",config,health,now,{"generation_id":"g"}))
  for source in (None,"schedule","manual","workflow_dispatch","push"):
   self.assertFalse(gate.should_run("discovery",config,health,now,{"generation_id":"g"},source))
  self.assertTrue(gate.should_run("discovery",config,health,now,{"generation_id":"g"},"watchdog"))
  research=dict(health,job="research")
  self.assertFalse(gate.should_run("research",config,research,now,{"generation_id":"g"},"watchdog"))

 def test_watchdog_workflows_wire_override_and_resilient_dispatch(self):
  # Text/runner-parser checks only: no YAML dependency in offline CI.
  universe=pathlib.Path(".github/workflows/hunter-cex-universe.yml").read_text()
  self.assertIn("      trigger_source:\n",universe.split("  schedule:")[0])
  self.assertIn("HUNTER_GATE_TRIGGER_SOURCE: ${{ inputs.trigger_source || github.event_name }}",universe)
  steps={s.get("name"):s for s in runner.workflow_steps("watchdog")}
  for name,step in steps.items():
   if name and name.startswith("Self-heal"):
    self.assertIs(step["continue-on-error"],True)
    self.assertIn("for attempt in",step["run"]);self.assertIn("pull --rebase",step["run"])
    self.assertTrue(runner.condition(step,{"monitor_stale":"true","discovery_stale":"true"}))
   if name and name.startswith("Dispatch stale"):
    self.assertTrue(step["if"].startswith("${{ !cancelled() && "))
  watchdog=pathlib.Path(".github/workflows/hunter-stale-watchdog.yml").read_text()
  dispatch=watchdog.split("Dispatch stale discovery workflow explicitly")[1].split("- name:")[0]
  self.assertIn('trigger_source: "watchdog"',dispatch)
  self.assertTrue(runner.workflow_steps("discovery"))

 def test_backups_remain_active_until_primary_verified(self):
  now=dt.datetime(2026,10,6,tzinfo=dt.timezone.utc)
  healthy={"schema":"hunter_runtime_job_health_v1","job":"research","status":"SUCCESS",
           "source":"VULTR_SYSTEMD","main_readback_verified":True,"scan_generation_id":"g",
           "completed_at_utc":now.isoformat(),"real_trading_enabled":False,
           "capital_authority":"NONE_SHADOW_ONLY"}
  config={"primary_jobs":{"research":True}}
  self.assertTrue(gate.should_run("research",{},healthy,now))
  self.assertFalse(gate.should_run("research",config,healthy,now,{"generation_id":"g"}))
  self.assertTrue(gate.should_run("research",config,healthy,now,{"generation_id":"new"}))
  self.assertTrue(gate.should_run("research",config,healthy,now,{}))
  for patch_doc in [{},{"status":"FAILURE"},{"real_trading_enabled":True},
                    {"completed_at_utc":(now-dt.timedelta(hours=2)).isoformat()},
                    {"completed_at_utc":(now+dt.timedelta(seconds=1)).isoformat()},
                    {"completed_at_utc":"invalid"},{"job":"discovery"},
                    {"main_readback_verified":False},{"source":"GITHUB_ACTIONS"}]:
   doc=patch_doc if not patch_doc else {**healthy,**patch_doc}
   self.assertTrue(gate.should_run("research",config,doc,now,{"generation_id":"g"}))
 def test_each_job_cadence_boundary(self):
  now=dt.datetime(2026,10,6,tzinfo=dt.timezone.utc)
  for job,max_age in gate.MAX_AGE.items():
   h={"schema":"hunter_runtime_job_health_v1","job":job,"status":"SUCCESS",
      "source":"VULTR_SYSTEMD","main_readback_verified":True,"scan_generation_id":"g",
      "real_trading_enabled":False,"capital_authority":"NONE_SHADOW_ONLY",
      "completed_at_utc":(now-dt.timedelta(seconds=max_age)).isoformat()}
   c={"primary_jobs":{job:True}}
   self.assertFalse(gate.should_run(job,c,h,now,{"generation_id":"g"}))
   self.assertTrue(gate.should_run(job,c,h,now+dt.timedelta(seconds=1),{"generation_id":"g"}))


class WorkflowAdapterTests(unittest.TestCase):
 def test_all_existing_workflow_steps_supported_without_strategy_rewrite(self):
  for job in runner.JOBS:
   steps=runner.workflow_steps(job)
   self.assertTrue(any("run" in s for s in steps))
   for s in steps:
    for value in s.get("env",{}).values():
     runner.resolve(value,{},"generation","sha")
    if "if" in s:
     runner.condition(s,{"discovery_stale":"true","downstream_stale":"false","monitor_stale":"false"})
 def test_unknown_templates_and_conditions_fail_closed(self):
  with self.assertRaisesRegex(RuntimeError,"UNSUPPORTED"):
   runner.resolve("${{ unexpected.expression }}",{},"g","s")
  with self.assertRaisesRegex(RuntimeError,"UNSUPPORTED"):
   runner.condition({"if":"unknown"}, {})
 def test_secret_resolution_is_only_environment_lookup(self):
  self.assertEqual(runner.resolve("${{ secrets.BYBIT_ALPHA_API_KEY }}",
                                 {"BYBIT_ALPHA_API_KEY":"private"},"g","s"),"private")
  self.assertEqual(runner.resolve("${{ secrets.MISSING }}",{},"g","s"),"")
 def test_auxiliary_jobs_never_publish_portfolios(self):
  for job in ("discovery","watchdog","blind-replay","missed-replay"):
   self.assertFalse(set(runner.PORTFOLIOS)&set(runner.output_paths(job)))
 def test_preview_cannot_run_persistence_or_server_self_heal(self):
  with tempfile.TemporaryDirectory() as d:
   pathlib.Path(d,"hunter-cex-universe-run.json").write_text('{"generation_id":"g"}')
   env={"GITHUB_OUTPUT":str(pathlib.Path(d,"out")),"GITHUB_ENV":str(pathlib.Path(d,"env"))}
   with patch.dict(os.environ,env),patch.object(runner,"RESULTS",pathlib.Path(d)),\
        patch.object(runner,"git") as git,patch.object(runner,"workflow_steps",return_value=[
         {"name":"Persist results","run":"git push origin HEAD:main"},
         {"name":"Self-heal stale monitor","run":"systemctl start monitor"}]),\
        patch.object(runner,"run_shell") as process,patch.object(runner,"readback") as readback:
    git.return_value.stdout="sha"
    self.assertEqual(runner.run_job("research",preview=True),[])
    process.assert_not_called();readback.assert_not_called()
 def test_required_step_failure_never_reaches_persistence(self):
  with tempfile.TemporaryDirectory() as d:
   pathlib.Path(d,"hunter-cex-universe-run.json").write_text('{"generation_id":"g"}')
   env={"GITHUB_OUTPUT":str(pathlib.Path(d,"out")),"GITHUB_ENV":str(pathlib.Path(d,"env"))}
   with patch.dict(os.environ,env),patch.object(runner,"RESULTS",pathlib.Path(d)),\
        patch.object(runner,"git") as git,patch.object(runner,"workflow_steps",return_value=[
         {"name":"Run replay","run":"false"},
         {"name":"Persist replay","if":"always()","run":"git push"}]),\
        patch.object(runner,"run_shell") as process,patch.object(runner,"readback") as readback:
    git.return_value.stdout="sha";process.return_value.returncode=1
    with self.assertRaisesRegex(RuntimeError,"JOB_STEP_FAILED"):runner.run_job("blind-replay")
    self.assertEqual(process.call_count,1);readback.assert_not_called()

class CriticalTimeoutTests(unittest.TestCase):
 def test_timeout_terminates_process_group(self):
  started=time.monotonic()
  with self.assertRaisesRegex(RuntimeError,'CRITICAL_PHASE_TIMEOUT'):
   runner.run_shell("sleep 5",dict(os.environ),'.',0.05)
  self.assertLess(time.monotonic()-started,2)

 def test_timeout_kills_term_resistant_grandchild_after_shell_exits(self):
  with tempfile.TemporaryDirectory() as d:
   child=pathlib.Path(d,'child.py');marker=pathlib.Path(d,'pid')
   child.write_text('import os,signal,time,pathlib\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\n'
                    'pathlib.Path('+repr(str(marker))+').write_text(str(os.getpid()))\ntime.sleep(30)\n')
   # The shell waits for a grandchild that explicitly closes inherited FDs.
   code='"'+sys.executable+'" -c '+__import__('shlex').quote(
       'import subprocess,sys;subprocess.run([sys.executable,'+repr(str(child))+'],close_fds=True)')
   with self.assertRaisesRegex(RuntimeError,'CRITICAL_PHASE_TIMEOUT'):
    runner.run_shell(code,dict(os.environ),d,.5)
   pid=int(marker.read_text())
   # A terminated orphan may briefly be a zombie before init reaps it.
   for _ in range(50):
    stat=pathlib.Path('/proc',str(pid),'stat')
    if not stat.exists() or stat.read_text().split()[2]=='Z':break
    time.sleep(.01)
   else:
    os.kill(pid,signal.SIGKILL)
    self.fail('TERM-resistant writer survived portfolio timeout')


class PushDiagnosticTests(unittest.TestCase):
 def test_push_failure_categories(self):
  import subprocess
  cases = [('remote: error: GH001 large files detected','POLICY_REJECTED'),
           ('remote: error: GH013 repository rule violations','POLICY_REJECTED'),
           ('Authentication failed','AUTHENTICATION_FAILED'),
           ('Permission denied (publickey)','AUTHENTICATION_FAILED'),
           ('[rejected] HEAD -> main (non-fast-forward)','RACE'),
           ('[rejected] HEAD -> main (fetch first)','RACE'),
           ('connection reset by peer','TRANSPORT_FAILED'),
           ('opaque failure','REJECTED_UNKNOWN')]
  for diagnostic, expected in cases:
   with self.subTest(diagnostic=diagnostic):
    self.assertEqual(runner.push_failure_category(
        subprocess.CompletedProcess([],1,'',diagnostic)),expected)

 def test_failure_diagnostic_is_redacted_and_bounded(self):
  import subprocess
  result=subprocess.CompletedProcess([],1,'','x'*5000+' Authorization: Bearer SECRET123')
  exc=runner.push_failure_exception('JOB_HEALTH_PUSH',result)
  self.assertLessEqual(len(exc.stderr_tail),2048)
  self.assertNotIn('SECRET123',exc.stderr_tail)
  self.assertIn('JOB_HEALTH_PUSH_REJECTED_UNKNOWN',str(exc))

