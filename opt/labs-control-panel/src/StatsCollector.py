import subprocess
import json
import re
import time
import os
from collections import deque

# Store up to 20 samples (200 seconds of history) to match frontend charts
HISTORY = {}
LIMIT = 20
CACHE_FILE = '/dev/shm/docker_stats.json'
INTERVAL = 10  # seconds — sample-site cadence (labs.selfmade.ninja)
REDIS_PREFIX = 'tomlabs:stats:'
REDIS_TTL = 60  # stale keys expire; frontend flags >20s as Not Live
MQ_EXCHANGE = 'node'
MQ_ROUTING_FMT = 'node.{name}.overview'

_redis = None
_mq_conn = None

def get_redis():
    """Lazy, self-healing Redis connection."""
    global _redis
    if _redis is None:
        import redis
        from config import Config
        _redis = redis.Redis(
            host='127.0.0.1', port=6379,
            password=Config().env('redis_admin_pass'),
            socket_connect_timeout=1, socket_timeout=1
        )
    return _redis

def redis_mirror(name, payload):
    """Mirror one container snapshot into the Redis cache store."""
    try:
        get_redis().setex(REDIS_PREFIX + name, REDIS_TTL, json.dumps(payload))
    except Exception as e:
        global _redis
        _redis = None
        print(f"Redis mirror failed for {name}: {e}")

def publish_mq(name, payload):
    """Publish one container frame to the topic exchange like the sample site."""
    global _mq_conn
    import pika

    try:
        if _mq_conn is None or _mq_conn.is_closed:
            from config import Config

            config = Config()
            host = os.environ.get('RABBITMQ_HOST') or config.env('amqp_host', '127.0.0.1')
            port = os.environ.get('RABBITMQ_PORT') or config.env('amqp_port', 5672)
            user = os.environ.get('RABBITMQ_USER') or config.env('amqp_user')
            password = os.environ.get('RABBITMQ_PASS') or config.env('amqp_pass')
            if not user or not password:
                raise RuntimeError(
                    'RabbitMQ credentials are missing; configure RABBITMQ_USER/RABBITMQ_PASS '
                    'or amqp_user/amqp_pass in env.json'
                )

            _mq_conn = pika.BlockingConnection(
                pika.ConnectionParameters(
                    host=host,
                    port=int(port),
                    credentials=pika.PlainCredentials(user, password),
                    socket_timeout=2, blocked_connection_timeout=2
                )
            )
        ch = _mq_conn.channel()
        ch.exchange_declare(exchange=MQ_EXCHANGE, exchange_type='topic', durable=True)
        ch.basic_publish(
            exchange=MQ_EXCHANGE,
            routing_key=MQ_ROUTING_FMT.format(name=name),
            body=json.dumps(payload),
            properties=pika.BasicProperties(
                content_type='application/json', delivery_mode=1
            )
        )
    except Exception as e:
        print(f"MQ publish failed for {name}: {e}")
        try:
            if _mq_conn is not None and not _mq_conn.is_closed:
                _mq_conn.close()
        except Exception:
            pass
        _mq_conn = None

def get_cpu_throttle_percent(container_id):
    """Read cgroup v2 CPU throttling stats for a container."""
    try:
        # Get container's long ID (full hash)
        result = subprocess.run(
            ["docker", "inspect", "--format", "{{.Id}}", container_id],
            capture_output=True, text=True, timeout=5
        )
        full_id = result.stdout.strip()
        
        # Try cgroup v2 first
        cgroup_path = f"/sys/fs/cgroup/system.slice/docker-{full_id}.scope/cpu.stat"
        if not os.path.exists(cgroup_path):
            # Try cgroup v1
            cgroup_path = f"/sys/fs/cgroup/cpu/docker/{full_id}/cpu.stat"
        
        if os.path.exists(cgroup_path):
            with open(cgroup_path, 'r') as f:
                stats = {}
                for line in f:
                    parts = line.strip().split()
                    if len(parts) == 2:
                        stats[parts[0]] = int(parts[1])
                
                nr_periods = stats.get('nr_periods', 0)
                nr_throttled = stats.get('nr_throttled', 0)
                
                if nr_periods > 0:
                    return round((nr_throttled / nr_periods) * 100, 1)
        
        # Fallback: try reading from host cgroup path via docker exec
        result = subprocess.run(
            ["docker", "exec", container_id, "cat", "/sys/fs/cgroup/cpu.stat"],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            stats = {}
            for line in result.stdout.strip().split('\n'):
                parts = line.strip().split()
                if len(parts) == 2:
                    try:
                        stats[parts[0]] = int(parts[1])
                    except ValueError:
                        pass
            
            nr_periods = stats.get('nr_periods', 0)
            nr_throttled = stats.get('nr_throttled', 0)
            
            if nr_periods > 0:
                return round((nr_throttled / nr_periods) * 100, 1)
    except Exception:
        pass
    
    return 0.0

def to_bytes(s):
    """Parse docker stats sizes like '1.46kB', '210MB', '358B' into SI bytes."""
    m = re.match(r'\s*([\d\.]+)\s*(\w+)', s or '')
    if not m:
        return 0.0
    val = float(m.group(1))
    mult = {'b': 1, 'kb': 1e3, 'mb': 1e6, 'gb': 1e9, 'tb': 1e12}.get(m.group(2).lower(), 1)
    return val * mult

def collect_all_stats():
    cmd = ["docker", "stats", "--no-stream", "--format", "{{json .}}"]
    while True:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            all_stats = {}
            for line in result.stdout.splitlines():
                if not line.strip(): continue
                data = json.loads(line)
                name = data['Name']
                # 1. Parse Numeric Values
                cpu = float(data['CPUPerc'].replace('%', ''))
                pids = int(data['PIDs'])
                
                mem_raw = data['MemUsage'].split(' / ')[0]
                mem_val = float(re.sub(r'[^\d\.]', '', mem_raw) or 0)
                mem = mem_val * 1024 if 'G' in mem_raw else mem_val
                
                net_parts = data['NetIO'].split(' / ')
                net = to_bytes(net_parts[0])
                net_tx = to_bytes(net_parts[1]) if len(net_parts) > 1 else 0.0

                block_parts = data['BlockIO'].split(' / ')
                block = to_bytes(block_parts[0])
                block_w = to_bytes(block_parts[1]) if len(block_parts) > 1 else 0.0
                
                # Get CPU throttling percentage
                container_id = data.get('ID', data.get('Container', ''))
                cpu_throttle = get_cpu_throttle_percent(container_id)

                # 2. Initialize History Deques
                if name not in HISTORY:
                    HISTORY[name] = {k: deque(maxlen=LIMIT) for k in ['cpu', 'mem', 'net', 'net_tx', 'block', 'block_w', 'pids', 'l1', 'l5', 'l15']}

                # 3. Calculate Simulated Load Averages
                l1 = round(cpu / 100, 4)
                l5 = round(sum(list(HISTORY[name]['cpu'])[-12:]) / 1200, 4) if HISTORY[name]['cpu'] else l1
                l15 = round(sum(list(HISTORY[name]['cpu'])[-20:]) / 2000, 4) if HISTORY[name]['cpu'] else l1

                # 4. Update History
                HISTORY[name]['cpu'].append(cpu)
                HISTORY[name]['mem'].append(mem)
                HISTORY[name]['net'].append(net)
                HISTORY[name]['net_tx'].append(net_tx)
                HISTORY[name]['block'].append(block)
                HISTORY[name]['block_w'].append(block_w)
                HISTORY[name]['pids'].append(pids)
                HISTORY[name]['l1'].append(l1)
                HISTORY[name]['l5'].append(l5)
                HISTORY[name]['l15'].append(l15)

                # 5. Build Final Data Object
                data.update({
                    "cpu_h": list(HISTORY[name]['cpu']),
                    "mem_h": list(HISTORY[name]['mem']),
                    "net_h": list(HISTORY[name]['net']),
                    "net_tx_h": list(HISTORY[name]['net_tx']),
                    "block_h": list(HISTORY[name]['block']),
                    "block_w_h": list(HISTORY[name]['block_w']),
                    "pids_h": list(HISTORY[name]['pids']),
                    "l1_h": list(HISTORY[name]['l1']),
                    "l5_h": list(HISTORY[name]['l5']),
                    "l15_h": list(HISTORY[name]['l15']),
                    "Load1": l1, "Load5": l5, "Load15": l15,
                    "PeakCPU": f"{max(HISTORY[name]['cpu']):.2f}%",
                    "HighMem": f"{max(HISTORY[name]['mem']):.1f} MB",
                    "MaxPID": max(HISTORY[name]['pids']),
                    "CPUThrottled": f"{cpu_throttle}%",
                    "last_update_time": round(time.time(), 6)
                })
                all_stats[name] = data

                # Mirror to the Redis cache store and push to RabbitMQ
                redis_mirror(name, data)
                publish_mq(name, data)

            # Atomic write - use backup file to prevent read races
            if all_stats:
                import tempfile
                tmp_fd, tmp_path = tempfile.mkstemp(dir='/dev/shm', suffix='.json')
                try:
                    with os.fdopen(tmp_fd, 'w') as f:
                        json.dump(all_stats, f)
                        f.flush()
                        os.fsync(f.fileno())
                    # Copy backup to main file (safer than rename for concurrent reads)
                    import shutil
                    shutil.copy2(tmp_path, CACHE_FILE)
                    os.chmod(CACHE_FILE, 0o644)  # Ensure www-data can read
                finally:
                    try: os.unlink(tmp_path)
                    except: pass
        except Exception as e: print(f"Error: {e}")
        time.sleep(INTERVAL)

if __name__ == "__main__": collect_all_stats()