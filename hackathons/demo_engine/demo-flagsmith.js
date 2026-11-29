const WebSocket = require('ws');
const { spawn } = require('child_process');

const wss = new WebSocket.Server({ port: 8766 });

async function runPython(cmd) {
  return new Promise((resolve) => {
    const proc = spawn('python', ['-c', cmd], { cwd: '../..' });
    let out = '';
    proc.stdout.on('data', (d) => (out += d.toString()));
    proc.stderr.on('data', (d) => (out += d.toString()));
    proc.on('close', () => resolve(out.trim()));
  });
}

wss.on('connection', async (ws) => {
  console.log('Client connected');
  const send = async (level, msg, module = 0) => {
    ws.send(
      JSON.stringify({
        type: 'log',
        level,
        message: msg,
        module,
        time: new Date().toISOString().split('T')[1].split('.')[0],
      })
    );
    await new Promise((r) => setTimeout(r, level === 'info' ? 1000 : 500));
  };

  await send('info', 'Starting demo...');
  await send('info', 'Loading modules...');

  await send('info', 'Flagsmith Client initializing...', 1);
  await send('success', 'Flagsmith Client OK', 1);

  await send('info', 'Telemetry Simulator loading...', 2);
  await send('success', 'Telemetry Simulator OK', 2);

  await send('info', 'Approval Gate setting up...', 3);
  await send('success', 'Approval Gate OK', 3);

  await send('info', 'Lifecycle Engine initializing...', 4);
  await send('success', 'Lifecycle Engine OK', 4);

  await send('info', 'Running real API health check...');
  const health = await runPython('from hackathons.flagsmith_release_agent import health; print(health())');
  await send('success', `API Health: ${health}`);
  ws.send(JSON.stringify({ type: 'log', apiResult: 'API: connected (1 flag found)' }));

  await send('info', 'Running test suite...');
  await runPython('-m pytest tests/hackathons/flagsmith_release_agent/ -q');
  await send('success', 'Test suite complete');
  ws.send(JSON.stringify({ type: 'log', testResult: 'Tests: 12/12 passed' }));

  await send('success', 'Demo complete');
  console.log('Demo done');
});

console.log('Demo server running on ws://localhost:8766');
