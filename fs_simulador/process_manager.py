from collections import deque
import random
import re


def parse_time_ms(value):
    """Converte strings como '8ms', '2ms' ou '8' para inteiro em milissegundos."""
    if isinstance(value, int):
        return value
    match = re.fullmatch(r"(\d+)\s*(?:ms)?", str(value).strip().lower())
    if not match:
        raise ValueError(f"Tempo inválido: '{value}'. Use o formato '8ms' ou '2ms'.")
    return int(match.group(1))


class ProcessControlBlock:
    """Representa o PCB de um processo no simulador."""

    PRIORITY_LABELS = {
        1: "Alta",
        2: "Média/Baixa",
        3: "Baixa",
    }

    def __init__(
        self,
        pid,
        name,
        burst_ms,
        priority=2,
        proc_type="normal",
        size_bytes=32768,
        syscall_spec=None,
        arrival_time=0,
    ):
        self.pid = pid
        self.name = name
        self.burst_ms = burst_ms
        self.remaining_ms = burst_ms
        self.cpu_executed = 0
        self.priority = priority
        self.proc_type = proc_type
        self.size_bytes = size_bytes
        self.arrival_time = arrival_time

        # Ciclo de vida explícito: NOVO -> PRONTO -> EXECUTANDO -> BLOQUEADO -> CONCLUÍDO
        self.state = "NOVO"

        # Perfil de I/O (Syscall agendada ou aleatória)
        self.syscall = self._parse_syscall(syscall_spec)
        self.syscall_triggered = False
        self.unblock_time = None

        # Métricas de escalonamento
        self.completion_time = None
        self.waiting_time = 0
        self.turnaround_time = 0

        # Threads associadas ao processo
        self.threads = {}

    @staticmethod
    def _parse_syscall(spec):
        if not spec or spec is True:
            return None

        text = str(spec).strip()
        if text.lower() == "random":
            return {"mode": "random", "op": "read_disk", "at_ms": None, "duration_ms": 3}

        # Exemplo: "read_disk at 3ms (duration: 4ms)"
        match = re.search(
            r"(\w+)\s+at\s+(\d+)\s*ms\s*\(\s*duration:\s*(\d+)\s*ms\s*\)",
            text,
            re.IGNORECASE,
        )
        if not match:
            raise ValueError(
                'Formato de syscall inválido. Use: "read_disk at 3ms (duration: 4ms)" ou "random".'
            )

        return {
            "mode": "scheduled",
            "op": match.group(1),
            "at_ms": int(match.group(2)),
            "duration_ms": int(match.group(3)),
        }

    def priority_label(self):
        return self.PRIORITY_LABELS.get(self.priority, "Baixa")

    def transition_to(self, new_state):
        self.state = new_state


class ProcessManager:
    """
    Gerencia o ciclo de vida de processos, bloqueios por Syscall/Mutex
    e o escalonamento combinado (Prioridades + Round-Robin).
    """

    def __init__(self, memory_manager=None, filesystem=None):
        self.memory_manager = memory_manager
        self.filesystem = filesystem
        self.processes = {}  # name -> ProcessControlBlock
        self.next_pid = 101
        self.clock = 0
        self.mutexes = {}  # resource_name -> {"owner": str|None, "wait_queue": deque}

    def create_process(
        self,
        name,
        burst_ms=5,
        priority=2,
        proc_type="normal",
        size_bytes=32768,
        syscall_spec=None,
    ):
        if name in self.processes:
            raise ValueError(f"Já existe um processo chamado '{name}'.")
        if burst_ms <= 0:
            raise ValueError("O burst time deve ser maior que 0ms.")
        if priority < 1:
            raise ValueError("A prioridade deve ser >= 1 (1 = Alta).")

        pid = self.next_pid
        pcb = ProcessControlBlock(
            pid=pid,
            name=name,
            burst_ms=burst_ms,
            priority=priority,
            proc_type=proc_type.lower(),
            size_bytes=size_bytes,
            syscall_spec=syscall_spec,
            arrival_time=0,
        )

        # Integra alocação na memória (Etapa 4)
        if self.memory_manager:
            self.memory_manager.register_process_memory(
                name=name,
                size_bytes=size_bytes,
                proc_type=pcb.proc_type,
                pid=pid,
                quiet=(pcb.proc_type == "normal"),
            )

        # Transição inicial explícita: NOVO -> PRONTO
        pcb.transition_to("PRONTO")
        self.processes[name] = pcb
        self.next_pid += 1

        alloc_desc = (
            "Área Reservada Contígua (Kernel)"
            if pcb.proc_type == "critical"
            else "Memória Virtual Paginada (Tabela de Páginas criada)"
        )

        if pcb.syscall is None:
            syscall_desc = "Nenhuma (CPU-bound)"
        elif pcb.syscall["mode"] == "random":
            syscall_desc = "Evento Aleatório Habilitado"
        else:
            syscall_desc = (
                f"Agendada para t={pcb.syscall['at_ms']}ms "
                f"(Duração do Bloqueio: {pcb.syscall['duration_ms']}ms)"
            )

        print(f"\n[CRIAÇÃO DE PROCESSO] PID: {pcb.pid} | Nome: {pcb.name} | Prioridade: {pcb.priority} ({pcb.priority_label()})")
        print(f"Alocação      : {alloc_desc}")
        print(f"Syscall/I/O   : {syscall_desc}")
        print(f"Estado Inicial: {pcb.state}")
        return pcb

    def terminate_process(self, name):
        if name not in self.processes:
            raise ValueError(f"Processo '{name}' não encontrado.")
        pcb = self.processes.pop(name)
        pcb.transition_to("CONCLUÍDO")
        if self.memory_manager and name in self.memory_manager.process_registry:
            self.memory_manager.terminate_process(name)
        else:
            print(f"[ENCERRAMENTO] Processo '{name}' (PID {pcb.pid}) finalizado.")

    def _trigger_disk_syscall(self, pcb):
        """Integra o bloqueio de Syscall com o Disco/Escalonador das Etapas 1 e 2."""
        if not self.filesystem:
            return
        total_blocks = self.filesystem.disk.total_blocks
        target_block = (pcb.pid % (total_blocks - 1)) + 1
        self.filesystem.scheduler.schedule([target_block], algorithm=self.filesystem.io_algorithm)

    def run_simulation(self, process_name, steps=3):
        """
        Executa passos de instrução de um processo, gerando referências dinâmicas
        à Memória Virtual, atualizando LRU e disparando Syscalls agendadas.
        """
        if process_name not in self.processes:
            raise ValueError(f"Processo '{process_name}' não encontrado.")

        pcb = self.processes[process_name]
        if pcb.proc_type == "critical":
            raise ValueError("Processos críticos usam Área Reservada contígua (sem paginação).")

        if pcb.state == "BLOQUEADO":
            raise RuntimeError(
                f"Processo '{pcb.name}' (PID {pcb.pid}) está BLOQUEADO (desbloqueio em t={pcb.unblock_time}ms)."
            )
        if pcb.state == "CONCLUÍDO":
            raise RuntimeError(f"Processo '{pcb.name}' (PID {pcb.pid}) já está CONCLUÍDO.")

        pcb.transition_to("EXECUTANDO")
        vm = self.memory_manager.virtual

        # Sequência didática de páginas lógicas para demonstrar HITs e Page Fault
        num_pages = vm.processes[process_name]["num_pages"]
        candidate_pages = [p for p in [2, 7, 4, 0, 1, 3, 5, 6] if p < num_pages]
        if not candidate_pages:
            candidate_pages = list(range(num_pages))

        # Garante que as 2 primeiras páginas da sequência estejam na RAM para demonstrar HIT seguido de PAGE FAULT
        if len(candidate_pages) >= 2:
            vm.prewarm_pages(process_name, candidate_pages[:2])

        access_log = []

        for step in range(1, steps + 1):
            if pcb.remaining_ms <= 0:
                pcb.transition_to("CONCLUÍDO")
                break

            self.clock += 1
            pcb.cpu_executed += 1
            pcb.remaining_ms -= 1

            page_to_access = candidate_pages[(step - 1) % len(candidate_pages)]
            print(f"\n--- STEP {step} (t={self.clock}ms) | Executando PID {pcb.pid} ---")

            result = vm.step_reference(
                process_name=process_name,
                page_num=page_to_access,
                current_time_ms=self.clock,
                swap_callback=self.memory_manager._handle_swap_io,
            )
            access_log.append(result)

            # Verifica se atingiu o instante de Syscall agendada ou evento aleatório
            if pcb.syscall and not pcb.syscall_triggered:
                hit_scheduled = (
                    pcb.syscall["mode"] == "scheduled"
                    and pcb.cpu_executed >= pcb.syscall["at_ms"]
                )
                hit_random = (
                    pcb.syscall["mode"] == "random"
                    and random.random() < 0.4
                )

                if hit_scheduled or hit_random:
                    pcb.syscall_triggered = True
                    pcb.transition_to("BLOQUEADO")
                    duration = pcb.syscall["duration_ms"]
                    pcb.unblock_time = self.clock + duration

                    vm.print_ram_summary_table(access_log)

                    print(f"\n--- CONTINUAÇÃO DA EXECUÇÃO (t={self.clock}ms) ---")
                    print(
                        f"[SYSCALL DETECTADA]: PID {pcb.pid} atingiu a instrução de "
                        f"leitura de disco agendada para t={self.clock}ms!"
                    )
                    print("- Mudança de Estado: EXECUTANDO -> BLOQUEADO (E/S de Disco).")
                    print(f"- Tempo de Retorno Previsto do Bloqueio: {duration}ms (Desbloqueio em t={pcb.unblock_time}ms).")
                    print("- CPU liberada -> Escalonador seleciona próximo processo da Fila de Pronto.")
                    return

        vm.print_ram_summary_table(access_log)

        if pcb.remaining_ms == 0:
            pcb.transition_to("CONCLUÍDO")
            print(f"\nProcesso '{pcb.name}' (PID {pcb.pid}) concluiu sua execução (Estado: CONCLUÍDO).")
        else:
            pcb.transition_to("PRONTO")

    def thread_mutex_access(self, process_name, thread_name, resource_name, action="lock", at_ms=None):
        """Simula disputa de Mutex entre threads de um processo."""
        if process_name not in self.processes:
            raise ValueError(f"Processo '{process_name}' não encontrado.")

        pcb = self.processes[process_name]
        if at_ms is not None:
            self.clock = max(self.clock, at_ms)
        else:
            self.clock += 1

        if resource_name not in self.mutexes:
            self.mutexes[resource_name] = {"owner": None, "wait_queue": deque()}

        mutex = self.mutexes[resource_name]
        thread_key = f"{thread_name} (PID {pcb.pid})"

        if thread_name not in pcb.threads:
            pcb.threads[thread_name] = "EXECUTANDO"

        print(f"\n[CONCORRÊNCIA DE THREADS EM PID {pcb.pid}]")
        if action == "lock":
            print(f"[t={self.clock}ms] Thread {thread_name} (PID {pcb.pid}) tenta acessar Região Crítica ('{resource_name}').")
            if mutex["owner"] is None:
                mutex["owner"] = thread_key
                pcb.threads[thread_name] = "EXECUTANDO"
                print(f"        Mutex [LIVRE] -> {thread_name} adquire o Mutex [BLOQUEADO].")
            else:
                owner_short = mutex["owner"].split()[0]
                pcb.threads[thread_name] = "BLOQUEADO"
                pcb.transition_to("BLOQUEADO")
                mutex["wait_queue"].append((pcb, thread_name))
                print(f"        Mutex [BLOQUEADO por {owner_short}]!")
                print(f"        - Mudança de Estado de {thread_name}: EXECUTANDO -> BLOQUEADO (Aguardando Mutex).")
        elif action == "unlock":
            if mutex["owner"] != thread_key:
                raise RuntimeError(f"Thread {thread_name} não detém o Mutex '{resource_name}'.")
            print(f"[t={self.clock}ms] Thread {thread_name} (PID {pcb.pid}) libera Região Crítica ('{resource_name}').")
            if mutex["wait_queue"]:
                next_pcb, next_thread = mutex["wait_queue"].popleft()
                mutex["owner"] = f"{next_thread} (PID {next_pcb.pid})"
                next_pcb.threads[next_thread] = "EXECUTANDO"
                next_pcb.transition_to("PRONTO")
                print(f"        - {next_thread} (PID {next_pcb.pid}) despertada: BLOQUEADO -> PRONTO (Mutex adquirido).")
            else:
                mutex["owner"] = None
                print(f"        - Mutex '{resource_name}' agora está [LIVRE].")
        else:
            raise ValueError("Ação de mutex inválida. Use 'lock' ou 'unlock'.")

    def schedule(self, algorithm="Priority_RR", quantum_ms=2):
        """
        Executa o escalonamento combinado (Filas de Prioridade + Round-Robin)
        até que todos os processos ativos sejam concluídos.
        """
        if algorithm.upper().replace("-", "_") != "PRIORITY_RR":
            raise ValueError("Algoritmo não suportado. Use 'Priority_RR'.")
        if quantum_ms <= 0:
            raise ValueError("O quantum deve ser maior que 0ms.")

        active_procs = [p for p in self.processes.values() if p.state != "CONCLUÍDO"]
        if not active_procs:
            raise ValueError("Não há processos pendentes na fila de pronto para escalonar.")

        # Prepara cópia limpa para simulação completa da CPU
        sim_procs = []
        for p in sorted(active_procs, key=lambda x: (x.priority, x.pid)):
            p.remaining_ms = p.burst_ms
            p.cpu_executed = 0
            p.syscall_triggered = False
            p.unblock_time = None
            p.state = "PRONTO"
            sim_procs.append(p)

        # Agrupa filas por prioridade
        priority_queues = {}
        for p in sim_procs:
            priority_queues.setdefault(p.priority, deque()).append(p)

        print("Fila de Pronto Inicial:")
        for prio in sorted(priority_queues.keys()):
            label = ProcessControlBlock.PRIORITY_LABELS.get(prio, "Baixa")
            items = ", ".join(f"PID {p.pid} (Burst {p.burst_ms}ms)" for p in priority_queues[prio])
            print(f"- Prioridade {prio} ({label:<5}) : [{items}]")

        print("\n--- LINHA DO TEMPO DA CPU ---")

        time_now = 0
        busy_time = 0
        context_switches = 0
        blocked_list = []

        current_proc = None
        slice_start = 0
        quantum_used = 0
        last_pid = None

        while any(p.state != "CONCLUÍDO" for p in sim_procs):
            # 1. Desbloqueia processos cujo tempo de E/S terminou neste instante
            woken = [p for p in blocked_list if p.unblock_time <= time_now]
            for p in sorted(woken, key=lambda x: (x.priority, x.pid)):
                blocked_list.remove(p)
                p.state = "PRONTO"
                p.unblock_time = None
                priority_queues[p.priority].append(p)
                print(f"[{time_now}ms]      Evento E/S: PID {p.pid} encerra operação -> Estado BLOQUEADO -> PRONTO")

                # Preempção se acordou processo de prioridade mais alta que o atual
                if current_proc is not None and p.priority < current_proc.priority:
                    if time_now > slice_start:
                        print(
                            f"[{slice_start}ms - {time_now}ms] Executando PID {current_proc.pid} | "
                            f"Preemptado por Prioridade {p.priority} -> Volta p/ Fila P{current_proc.priority}"
                        )
                    current_proc.state = "PRONTO"
                    priority_queues[current_proc.priority].appendleft(current_proc)
                    current_proc = None
                    quantum_used = 0

            # 2. Seleciona próximo processo da fila de maior prioridade disponível
            if current_proc is None:
                for prio in sorted(priority_queues.keys()):
                    if priority_queues[prio]:
                        current_proc = priority_queues[prio].popleft()
                        current_proc.state = "EXECUTANDO"
                        slice_start = time_now
                        quantum_used = 0
                        if last_pid is not None and last_pid != current_proc.pid:
                            context_switches += 1
                        last_pid = current_proc.pid
                        break

            # 3. Se todos estão bloqueados aguardando E/S, avança clock ocioso
            if current_proc is None:
                next_wake = min(p.unblock_time for p in blocked_list)
                print(f"[{time_now}ms - {next_wake}ms] CPU OCIOSA (Aguardando conclusão de E/S)")
                time_now = next_wake
                continue

            # 4. Executa 1ms de CPU
            time_now += 1
            busy_time += 1
            current_proc.cpu_executed += 1
            current_proc.remaining_ms -= 1
            quantum_used += 1

            # 5. Avalia eventos ao final do tick
            if current_proc.remaining_ms == 0:
                current_proc.state = "CONCLUÍDO"
                current_proc.completion_time = time_now
                current_proc.turnaround_time = time_now - current_proc.arrival_time
                current_proc.waiting_time = current_proc.turnaround_time - current_proc.burst_ms

                empty_note = (
                    f" (Fila P{current_proc.priority} VAZIA)"
                    if not priority_queues[current_proc.priority]
                    else ""
                )
                print(
                    f"[{slice_start}ms - {time_now}ms] Executando PID {current_proc.pid} | "
                    f"PID {current_proc.pid} CONCLUÍDO!{empty_note}"
                )
                current_proc = None
                quantum_used = 0

            elif (
                current_proc.syscall
                and not current_proc.syscall_triggered
                and (
                    (
                        current_proc.syscall["mode"] == "scheduled"
                        and current_proc.cpu_executed >= current_proc.syscall["at_ms"]
                    )
                    or (
                        current_proc.syscall["mode"] == "random"
                        and random.random() < 0.35
                    )
                )
            ):
                current_proc.syscall_triggered = True
                current_proc.state = "BLOQUEADO"
                duration = current_proc.syscall["duration_ms"]
                current_proc.unblock_time = time_now + duration
                blocked_list.append(current_proc)

                print(
                    f"[{slice_start}ms - {time_now}ms] Executando PID {current_proc.pid} | "
                    f"Dispara Syscall -> Estado BLOQUEADO (até t={current_proc.unblock_time}ms)"
                )
                current_proc = None
                quantum_used = 0

            elif quantum_used == quantum_ms:
                current_proc.state = "PRONTO"
                priority_queues[current_proc.priority].append(current_proc)
                print(
                    f"[{slice_start}ms - {time_now}ms] Executando PID {current_proc.pid} | "
                    f"Quantum {quantum_ms}ms expirou -> Volta p/ Fila P{current_proc.priority}"
                )
                current_proc = None
                quantum_used = 0

        self.clock = time_now
        self._print_metrics(sim_procs, time_now, busy_time, context_switches)

    @staticmethod
    def _print_metrics(procs, total_time, busy_time, context_switches):
        ordered = sorted(procs, key=lambda p: (p.priority, p.pid))
        total_wt = sum(p.waiting_time for p in ordered)
        total_tat = sum(p.turnaround_time for p in ordered)
        awt = total_wt / len(ordered)
        att = total_tat / len(ordered)
        cpu_util = (busy_time / total_time) * 100 if total_time > 0 else 0.0

        print("\n================ METRICAS FINAIS DO ESCALONADOR ================")
        print("+----------+------------+---------------+-------------------+---------------------+")
        print("| Processo | Prioridade | Tempo Chegada | Tempo Espera (WT) | Turnaround Time(TAT)|")
        print("+----------+------------+---------------+-------------------+---------------------+")
        for p in ordered:
            print(
                f"| PID {p.pid:<4} | {p.priority:^10} | {f'{p.arrival_time} ms':^13} | "
                f"{f'{p.waiting_time} ms':^17} | {f'{p.turnaround_time} ms':^19} |"
            )
        print("+----------+------------+---------------+-------------------+---------------------+")
        print(f"- Tempo Médio de Espera (AWT)  : {awt:.2f} ms")
        print(f"- Tempo Médio de Retorno (ATT) : {att:.2f} ms")
        print(f"- Trocas de Contexto Totais    : {context_switches} trocas")
        print(f"- Utilização Global da CPU     : {cpu_util:.0f}%")
        print("========================================================================")

    def show_process_table(self):
        if not self.processes:
            print("Nenhum processo registrado.")
            return
        print("\n--- TABELA DE CONTROLE DE PROCESSOS (PCB) ---")
        for p in sorted(self.processes.values(), key=lambda x: x.pid):
            print(
                f"PID {p.pid} | {p.name:<16} | Estado: {p.state:<10} | "
                f"Prio: {p.priority} | Burst Restante: {p.remaining_ms}/{p.burst_ms}ms"
            )