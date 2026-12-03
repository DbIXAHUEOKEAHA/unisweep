'''
Unisweep driver for Thorlabs Elliptec rotation mounts (ELL16, ELL21, ELL14, ELL18).

Set and get two parameters:
    angle   the mount angle, in degrees
    power   relative transmitted power, following cos^4(angle), so that
            angle 0 is maximum power (1) and angle 90 is zero.

Protocol (ELLx modules protocol manual, Issue 10):
    9600 baud, 8 data bits, no parity, 1 stop bit, no flow control.
    Commands are ASCII: <address><2-letter command><data in hex>, terminated '\r\n'.
    Lower case is sent by the PC, upper case comes back from the module.

Requirements:  pip install pyserial

Address (Unisweep 'Devices' menu):
    'COM11'        -> module at bus address 0 (the factory default)
    'COM11,1'      -> module at bus address 1, for a daisy chain

Degrees are converted with the pulses-per-revolution value the module reports
itself in its 'in' reply, so no constant has to be edited for a different model.
'''

import math
import time

import serial

# status codes of the GS reply
ERRORS = {
    0: 'ok',
    1: 'communication time out',
    2: 'mechanical time out',
    3: 'command error or not supported',
    4: 'value out of range',
    5: 'module isolated',
    6: 'module out of isolation',
    7: 'initializing error',
    8: 'thermal error',
    9: 'busy',
    10: 'sensor error',
    11: 'motor error',
    12: 'out of range',
    13: 'over current error',
}


class Elliptec():

    def __init__(self, adress='COM11', timeout=10.0):
        self.adress = adress
        self.timeout = timeout
        self.open()

        # ---------------- Unisweep interface ----------------
        self.set_options = ['angle', 'power']
        self.get_options = ['angle', 'power']
        self.loggable = ['IDN', 'angle', 'power']

        # the mount jumps to the target and the reply comes back when it is
        # there, so the sweeper steps through angles rather than ramping
        self.sweepable = [False, False]
        self.maxspeed = [None, None]
        self.eps = [0.05, 0.002]           # deg (bidirectional repeatability), -

        # move by the shorter way round when that is less travel, as the
        # manual recommends (350 deg -> 5 deg is 15 deg CW, not 345 deg CCW)
        self.shortest_path = True

    # ------------------------------------------------------------------ #
    # connection
    # ------------------------------------------------------------------ #
    def open(self):
        a = str(self.adress).strip()
        port, _, bus = a.partition(',')
        self.bus = bus.strip() if bus.strip() else '0'

        self.serial = serial.Serial(port.strip(), 9600, bytesize=serial.EIGHTBITS,
                                    parity=serial.PARITY_NONE,
                                    stopbits=serial.STOPBITS_ONE,
                                    timeout=self.timeout, write_timeout=1)
        time.sleep(0.1)
        self.serial.reset_input_buffer()
        self.serial.reset_output_buffer()

        # the module reports its own model and encoder scaling
        reply = self.ask('in')
        if len(reply) < 33 or reply[1:3] != 'IN':
            raise RuntimeError(f'Elliptec: no module answered on {port} at bus '
                               f'address {self.bus} (reply {reply!r})')
        self.model = int(reply[3:5], 16)
        self.serial_number = reply[5:13]
        self.firmware = reply[17:19]
        self.travel = int(reply[21:25], 16)              # deg
        self.pulses = int(reply[25:33], 16)              # counts per revolution
        if self.pulses <= 0:
            raise RuntimeError('Elliptec: module reported no encoder scaling')

    def close(self):
        try:
            self.serial.close()
        except Exception:
            pass

    def __del__(self):
        self.close()

    # ------------------------------------------------------------------ #
    # low level
    # ------------------------------------------------------------------ #
    def ask(self, command):
        ''' send one command, e.g. ask('gp'), and return the reply '''
        self.serial.reset_input_buffer()
        self.serial.write((self.bus + command + '\r\n').encode())
        self.serial.flush()
        return self.serial.read_until(b'\r\n').decode(errors='ignore').strip()

    @staticmethod
    def _to_counts(reply):
        ''' the 8 hex characters of a PO reply, as a signed 32-bit number '''
        counts = int(reply[3:11], 16)
        return counts - (1 << 32) if counts >= (1 << 31) else counts

    def _check(self, reply):
        ''' print the meaning of a GS reply; returns the code '''
        code = int(reply[3:5], 16)
        if code:
            print(f'Elliptec: {ERRORS.get(code, "unknown error " + str(code))}')
        return code

    def _move(self, command):
        '''
        Send a move command.  The module answers PO with the final position
        when the move is done, or GS with a status if it refused.
        '''
        reply = self.ask(command)
        if reply[1:3] == 'PO':
            return self._to_counts(reply) * 360.0 / self.pulses
        if reply[1:3] == 'GS':
            self._check(reply)
        else:
            print(f'Elliptec: unexpected reply {reply!r}')
        return float('nan')

    # ------------------------------------------------------------------ #
    # get options
    # ------------------------------------------------------------------ #
    def IDN(self):
        return (f'Thorlabs ELL{self.model} s/n {self.serial_number} '
                f'fw {self.firmware}, {self.pulses} counts/rev')

    def angle(self):
        ''' current angle, deg '''
        reply = self.ask('gp')
        if reply[1:3] != 'PO':
            print(f'Elliptec: could not read the position (reply {reply!r})')
            return float('nan')
        return self._to_counts(reply) * 360.0 / self.pulses

    def power(self):
        ''' relative transmitted power, cos^4 of the current angle (1 at 0 deg) '''
        a = self.angle()
        return math.cos(math.radians(a)) ** 4

    def status(self):
        ''' status code of the module, 0 = ok '''
        return self._check(self.ask('gs'))

    # ------------------------------------------------------------------ #
    # set options
    # ------------------------------------------------------------------ #
    def set_angle(self, value=0.0, speed=None):
        '''
        Move to an absolute angle, deg.  The mount accepts 0 to 359.99 only, so
        values outside that are wrapped round.  `speed` is ignored; the mount
        has no speed setting.
        '''
        target = float(value) % 360.0

        if self.shortest_path:
            now = self.angle()
            if now == now:                           # not nan
                delta = (target - now + 180.0) % 360.0 - 180.0
                if abs(delta) < abs(target - now):
                    return self.set_shift(delta)

        counts = int(round(target * self.pulses / 360.0))
        return self._move(f'ma{counts & 0xFFFFFFFF:08X}')
    
    def set_power(self, value=1.0, speed=None):
        '''
        Set the relative transmitted power, 0 to 1, by turning the mount to
        angle = arccos(power^(1/4)).  1 gives 0 deg, 0 gives 90 deg.
        '''
        value = float(value)
        if not (0.0 <= value <= 1.0):
            print('Elliptec: power must be 0 to 1, clipping')
            value = min(max(value, 0.0), 1.0)
        return self.set_angle(math.degrees(math.acos(value ** 0.25)))

    def set_shift(self, value=0.0, speed=None):
        ''' move by a relative amount, deg (negative turns the other way) '''
        counts = int(round(float(value) * self.pulses / 360.0))
        return self._move(f'mr{counts & 0xFFFFFFFF:08X}')

    # ------------------------------------------------------------------ #
    # occasional use, not sweep options
    # ------------------------------------------------------------------ #
    def home(self, counterclockwise=False):
        ''' return to the zero position '''
        return self._move(f'ho{1 if counterclockwise else 0}')

    def stop(self):
        ''' stop a move in progress '''
        return self._check(self.ask('st'))


def main():
    device = Elliptec(adress='COM11')
    print(device.IDN())
    print(f'angle = {device.angle()}')
    device.set_angle(45)
    print(f'angle = {device.angle()}')
    device.close()


if __name__ == '__main__':
    main()