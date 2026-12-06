import asyncio
import atexit
import os
import sys
import threading
import time
from datetime import timedelta
from enum import Enum

import requests
import serial
import gpiod
from gpiod.line import Bias, Direction, Edge, Value
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger

import alarms  # defines ALARM_TIMES
import config  # defines HOME_ASSISTANT_URL and HOME_ASSISTANT_TOKEN

# GPIO

GPIO_CHIP = "/dev/gpiochip0"
ROTARY_LINE = 18  # BCM number of physical pin 12
UART_LINE = 4  # BCM number of physical pin 7

rotaryRequest = None
uartRequest = None


def closeRotary():
    global rotaryRequest, uartRequest
    for request in (rotaryRequest, uartRequest):
        if request is not None:
            request.release()
    rotaryRequest = None
    uartRequest = None


atexit.register(closeRotary)


# Rotary Producer


# Kernel notifies on each pulse.
def setupRotary(
    queue: asyncio.Queue,
    loop: asyncio.AbstractEventLoop,
    dialHasFinishedRotatingAfter=0.3,
    settleTime=0.015,
):
    global rotaryRequest
    count = 0
    finishTimer = None
    settleTimer = None

    rotaryRequest = gpiod.request_lines(
        GPIO_CHIP,
        consumer="rotary",
        config={
            ROTARY_LINE: gpiod.LineSettings(
                direction=Direction.INPUT,
                edge_detection=Edge.BOTH,
                bias=Bias.PULL_UP,
            )
        },
    )
    stableLevel = rotaryRequest.get_value(ROTARY_LINE) == Value.ACTIVE

    def flush():  # the dial stopped moving, report the digit
        nonlocal count, finishTimer
        number, count, finishTimer = count, 0, None
        print("Read " + str(number), flush=True)
        queue.put_nowait(number)

    def settle():  # the pin has been quiet for settleTime: trust its level
        nonlocal count, finishTimer, settleTimer, stableLevel
        settleTimer = None
        level = rotaryRequest.get_value(ROTARY_LINE) == Value.ACTIVE
        if level == stableLevel:
            return  # it bounced and came back, no real change
        stableLevel = level
        if level:  # a real pulse
            count += 1
            if finishTimer is not None:
                finishTimer.cancel()
            finishTimer = loop.call_later(dialHasFinishedRotatingAfter, flush)

    def onEdge():  # any edge, rising or falling: restart the settle timer
        nonlocal settleTimer
        rotaryRequest.read_edge_events()  # drain everything queued, including bounce
        if settleTimer is not None:
            settleTimer.cancel()
        settleTimer = loop.call_later(settleTime, settle)

    loop.add_reader(rotaryRequest.fileno(), onEdge)


# Terminal Input Producer


# Manual control and clean exit when testing
async def readInput(queue: asyncio.Queue):
    if "--headless" not in sys.argv[1:]:
        while True:
            line = await asyncio.to_thread(input, "> ")
            if line == "exit" or line == "q":
                for task in asyncio.all_tasks():
                    if task is not asyncio.current_task():
                        task.cancel()
                break
            try:
                number = int(line)
            except ValueError:
                continue
            await queue.put(number)


# Router

# number -> indexes into outQueues (see rotary() for the order)
# 0: Home Assistant, 1: Arduino, 2: alarm toggle, 3: restart
ROUTES = {
    1: [0],
    2: [0],
    3: [0],
    4: [0],
    5: [1],
    6: [1],
    7: [0, 1],
    9: [2],
    10: [3],
}


async def routeNumbers(inQueue: asyncio.Queue, outQueues: list[asyncio.Queue]):
    while True:
        number = await inQueue.get()
        routes = ROUTES.get(number, [])
        if not routes:
            print("Can't route " + str(number), flush=True)
        for index in routes:
            outQueues[index].put_nowait(number)
        inQueue.task_done()


# Home Assistant Consumer


headers = {
    "Authorization": "Bearer " + config.HOME_ASSISTANT_TOKEN,
    "Content-Type": "application/json",
}

BEDSIDE_LAMP = "switch.bedroom_bedside_lamp_switch"
LED_STRIP = "switch.bedroom_led_strip_switch"


def pressSwitch(session: requests.Session, action: str, devices: list[str]):
    try:
        response = session.post(
            config.HOME_ASSISTANT_URL + "/api/services/switch/" + action,
            headers=headers,
            json={"entity_id": devices},
            timeout=10,
        )
        response.raise_for_status()
    except requests.RequestException as error:
        print("Home Assistant request failed: " + str(error), flush=True)


# Change any Home Assistant toggle
async def homeAssistant(queue: asyncio.Queue):
    session = requests.Session()
    while True:
        action, devices = await queue.get()
        try:
            await asyncio.to_thread(pressSwitch, session, action, devices)
        finally:
            queue.task_done()


# Mini router to make toggling separate
# number -> (action, devices, whether it should cancel a running alarm)
HOME_ASSISTANT_COMMANDS = {
    1: ("turn_on", [BEDSIDE_LAMP, LED_STRIP], True),
    2: ("turn_off", [BEDSIDE_LAMP, LED_STRIP], True),
    3: ("toggle", [BEDSIDE_LAMP], False),
    4: ("toggle", [LED_STRIP], True),
    7: ("turn_off", [BEDSIDE_LAMP], True),
}


async def homeAssistantRouter(inQueue: asyncio.Queue, outQueue: asyncio.Queue):
    while True:
        number = await inQueue.get()
        command = HOME_ASSISTANT_COMMANDS.get(number)
        if command is None:
            print("No Home Assistant action for " + str(number), flush=True)
        else:
            action, devices, stopsAlarm = command
            if stopsAlarm:
                alarmStopEarly.set()
            await outQueue.put([action, devices])
        inQueue.task_done()


# Arduino Serial Consumer

uartRequest = gpiod.request_lines(
    GPIO_CHIP,
    consumer="arduino-uart",
    config={UART_LINE: gpiod.LineSettings(direction=Direction.OUTPUT, output_value=Value.ACTIVE)},
)


def setUart(high: bool):
    uartRequest.set_value(UART_LINE, Value.ACTIVE if high else Value.INACTIVE)


arduinoLock = threading.RLock()


# Send any bytes, blocking
def sendToArduinoRaw(data, maxAttempts=5):
    with arduinoLock:
        for attempt in range(maxAttempts):
            setUart(False)
            try:
                with serial.Serial("/dev/serial0", 9600, timeout=1) as ser:
                    ser.reset_input_buffer()
                    ser.write(bytes(data + [sum(data) % 256]))
                    time.sleep(2)
                    if ser.in_waiting == 0:
                        print("Failed to send to Arduino", flush=True)
                        return None
                    if ser.read() != b"\x00":
                        # print(type(response), response, response[0], response[1], response[2], response[3], response[4], flush=True)
                        return ser.read(5)
            finally:
                setUart(True)
            time.sleep(2)
        print("Arduino still busy after " + str(maxAttempts) + " attempts", flush=True)
        return None


# Use paramaters to send
def sendToArduino(fade, brightness, mode, color=[]):
    return sendToArduinoRaw([fade, brightness, mode] + color)


async def sendToArduinoAsync(*args, **kwargs):
    return await asyncio.to_thread(sendToArduino, *args, **kwargs)


# number -> (fade, brightness, mode, color)
ARDUINO_ACTIONS = {
    5: (1, 119, 0, []),  # white
    6: (1, 119, 1, []),  # RGB
    7: (1, 153, 6, [255, 105, 180]),  # pink
}


# Consumer
async def arduino(queue: asyncio.Queue):
    while True:
        number = await queue.get()
        action = ARDUINO_ACTIONS.get(number)
        if action is None:
            print("No arduino action for " + str(number), flush=True)
        else:
            alarmStopEarly.set()
            await sendToArduinoAsync(*action)
        queue.task_done()


# Alarm Consumer and Control


class AlarmState(Enum):
    on = 0
    skip = 1
    off = 2

    def next(self):
        cls = self.__class__
        return cls((self.value + 1) % len(cls))


alarmState = AlarmState.on
alarmStopEarly = asyncio.Event()


# Display state on LED Strip, blocking
def alarmResponse():
    color = [255, 0, 0]  # red
    if alarmState == AlarmState.on:
        color = [0, 255, 0]  # green
    elif alarmState == AlarmState.skip:
        color = [255, 255, 0]  # yellow
    with arduinoLock:  # keep anything else from sneaking in between these sends
        old = sendToArduino(1, 119, 6, color)
        time.sleep(2)
        if old is not None:
            sendToArduinoRaw([1] + [x for x in old])
        else:
            sendToArduino(1, 119, 1)


async def alarmResponseAsync(*args, **kwargs):
    return await asyncio.to_thread(alarmResponse, *args, **kwargs)


# Change alarm state
async def alarmToggle(queue: asyncio.Queue):
    global alarmState
    while True:
        number = await queue.get()
        if number == 9:  # skip and on/off toggle
            alarmStopEarly.set()
            alarmState = alarmState.next()
            await alarmResponseAsync()
        else:
            print("No alarm action for " + str(number), flush=True)
        queue.task_done()


# Sleep, but wake immediately if the alarm gets cancelled
async def sleepUnlessStopped(seconds):
    try:
        await asyncio.wait_for(alarmStopEarly.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def alarm(homeAssistantQueue: asyncio.Queue):
    global alarmState
    if alarmState == AlarmState.skip:
        alarmState = AlarmState.on
    elif alarmState == AlarmState.on:
        alarmStopEarly.clear()
        await homeAssistantQueue.put(["turn_on", [LED_STRIP]])
        await homeAssistantQueue.join()
        if await sleepUnlessStopped(10):
            return
        await sendToArduinoAsync(0, 17, 0)
        for brightness in range(17 * 2, 17 * 7 + 1, 17):
            if await sleepUnlessStopped(60 * 5):
                return
            await sendToArduinoAsync(0, brightness, 0)
        if not alarmStopEarly.is_set():
            await homeAssistantQueue.put(["turn_on", [BEDSIDE_LAMP]])


# Restart Consumer


async def restart(queue: asyncio.Queue):
    while True:
        number = await queue.get()
        if number == 10:
            # os.execl skips atexit handlers
            closeGpio()
            os.execl(sys.executable, sys.executable, *sys.argv)
        else:
            print("No restart action for " + str(number), flush=True)
        queue.task_done()


# Asyncio Producer, Router, and Consumer Setup


async def rotary(homeAssistantQueue: asyncio.Queue):
    numberQueue = asyncio.Queue()
    homeAssistantRouterQueue, arduinoQueue, alarmToggleQueue, restartQueue = (
        asyncio.Queue(),
        asyncio.Queue(),
        asyncio.Queue(),
        asyncio.Queue(),
    )
    setupRotary(numberQueue, asyncio.get_running_loop())
    producers = [
        asyncio.create_task(readInput(numberQueue)),
    ]
    routers = [
        asyncio.create_task(
            routeNumbers(
                numberQueue,
                [homeAssistantRouterQueue, arduinoQueue, alarmToggleQueue, restartQueue],
            )
        ),
        asyncio.create_task(homeAssistantRouter(homeAssistantRouterQueue, homeAssistantQueue)),
    ]
    consumers = [
        asyncio.create_task(homeAssistant(homeAssistantQueue)),
        asyncio.create_task(arduino(arduinoQueue)),
        asyncio.create_task(alarmToggle(alarmToggleQueue)),
        asyncio.create_task(restart(restartQueue)),
    ]
    await asyncio.gather(*producers, *routers, *consumers)


# Alarm Setup


# Fires `offset` before a wrapped trigger
class EarlierTrigger(BaseTrigger):
    def __init__(self, trigger: BaseTrigger, offset: timedelta):
        self.trigger = trigger
        self.offset = offset

    def get_next_fire_time(self, previous_fire_time, now):
        if previous_fire_time is not None:
            previous_fire_time += self.offset
        fireTime = self.trigger.get_next_fire_time(previous_fire_time, now + self.offset)
        return None if fireTime is None else fireTime - self.offset


async def alarmSchedule(homeAssistantQueue: asyncio.Queue):
    startEarly = timedelta(minutes=30, seconds=10)
    scheduler = AsyncIOScheduler()
    for entry in alarms.TIMES:
        scheduler.add_job(
            alarm,
            EarlierTrigger(
                CronTrigger(
                    day_of_week=entry["day"],
                    hour=entry["hour"],
                    minute=entry["minute"],
                    second=0,
                ),
                startEarly,
            ),
            args=[homeAssistantQueue],
            misfire_grace_time=300,  # allow running up to 5 mins late
        )
    scheduler.start()
    try:
        await asyncio.Event().wait()  # sleep forever without waking up
    finally:
        scheduler.shutdown()


# Main


async def main():
    homeAssistantQueue = asyncio.Queue()
    try:
        await asyncio.gather(rotary(homeAssistantQueue), alarmSchedule(homeAssistantQueue))
    except asyncio.CancelledError:
        pass


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
