#[cfg(any(feature = "v3", not(feature = "timer-func")))]
use esp_hal::gpio::AnyPin;
use esp_hal::gpio::Pin;
use esp_hal::{
    gpio::{Input, InputConfig, Pull},
    peripherals::{AES, BT, FLASH, FROM_CPU_INTR0, Peripherals, TIMG0, TIMG1, WIFI},
    timer::timg::TimerGroup,
};

#[cfg(feature = "v4")]
use crate::utils::shared_i2c::SharedI2C;

pub struct Board {
    // peripherals
    pub timg0: TimerGroup<'static, TIMG0<'static>>,
    pub timg1: TimerGroup<'static, TIMG1<'static>>,
    #[cfg(not(feature = "timer-func"))]
    pub uart1: esp_hal::peripherals::UART1<'static>,
    pub wifi: WIFI<'static>,
    pub bt: BT<'static>,
    pub aes: AES<'static>,
    pub flash: FLASH<'static>,
    pub sw_interrupt: FROM_CPU_INTR0<'static>,

    // spi
    #[cfg(feature = "v3")]
    pub spi2: esp_hal::peripherals::SPI2<'static>,
    #[cfg(feature = "v3")]
    pub spi_dma: esp_hal::peripherals::DMA_CH0<'static>,
    #[cfg(feature = "v3")]
    pub miso: AnyPin<'static>,
    #[cfg(feature = "v3")]
    pub mosi: AnyPin<'static>,
    #[cfg(feature = "v3")]
    pub sck: AnyPin<'static>,
    #[cfg(feature = "v3")]
    pub cs: adv_shift_registers::wrappers::ShifterPin,

    #[cfg(feature = "v4")]
    pub display_rst: esp_hal::gpio::Output<'static>,
    #[cfg(feature = "v4")]
    pub i2c: SharedI2C,
    #[cfg(feature = "v4")]
    pub buzzer: esp_hal::ledc::channel::Channel<'static, esp_hal::ledc::LowSpeed>,

    #[cfg(not(feature = "timer-func"))]
    pub stackmat_rx: AnyPin<'static>,

    #[cfg(feature = "v4")]
    pub buttons: [Input<'static>; 4],

    #[cfg(all(feature = "v4", feature = "timer-func"))]
    pub pads: (Input<'static>, Input<'static>),

    /// AXP2101 IRQ (open drain, active low, R4 pull-up)
    #[cfg(feature = "v5")]
    pub pmic_irq: Input<'static>,

    #[cfg(feature = "v3")]
    pub battery: esp_hal::peripherals::GPIO2<'static>,
    #[cfg(feature = "v3")]
    pub adc1: esp_hal::peripherals::ADC1<'static>,
    #[cfg(feature = "v3")]
    pub button_input: Input<'static>,

    #[cfg(feature = "v3")]
    pub buttons_shifter: adv_shift_registers::wrappers::ShifterValue,
    #[cfg(feature = "v3")]
    pub lcd: adv_shift_registers::wrappers::ShifterValue,

    /// the console the simulator's commands come in on
    #[cfg(feature = "sim")]
    pub usb_device: esp_hal::peripherals::USB_DEVICE<'static>,
    /// unconnected on the PCB: the simulated button matrix's row handshake (see `sim`)
    #[cfg(all(feature = "v3", feature = "sim"))]
    pub matrix_ack: Input<'static>,
}

#[cfg(feature = "v4")]
impl Board {
    pub fn init(peripherals: Peripherals) -> Board {
        let timg0 = TimerGroup::new(peripherals.TIMG0);
        let timg1 = TimerGroup::new(peripherals.TIMG1);
        let wifi = peripherals.WIFI;
        let bt = peripherals.BT;
        let aes = peripherals.AES;
        let flash = peripherals.FLASH;
        let sw_interrupt = peripherals.FROM_CPU_INTR0;

        let display_rst = esp_hal::gpio::Output::new(
            peripherals.GPIO7,
            esp_hal::gpio::Level::Low,
            Default::default(),
        );

        let mut ledc = esp_hal::ledc::Ledc::new(peripherals.LEDC);
        ledc.set_global_slow_clock(esp_hal::ledc::LSGlobalClkSource::APBClk);
        let mut lstimer0 =
            ledc.timer::<esp_hal::ledc::LowSpeed>(esp_hal::ledc::timer::Number::Timer0);
        {
            use esp_hal::ledc::timer::TimerIFace;
            _ = lstimer0.configure(esp_hal::ledc::timer::config::Config {
                duty: esp_hal::ledc::timer::config::Duty::Duty5Bit,
                clock_source: esp_hal::ledc::timer::LSClockSource::APBClk,
                frequency: esp_hal::time::Rate::from_hz(2_500),
            });
        }
        static LSTIMER0: static_cell::StaticCell<
            esp_hal::ledc::timer::Timer<'static, esp_hal::ledc::LowSpeed>,
        > = static_cell::StaticCell::new();
        let lstimer0: &'static _ = LSTIMER0.init(lstimer0);
        let mut buzzer = ledc.channel::<esp_hal::ledc::LowSpeed>(
            esp_hal::ledc::channel::Number::Channel0,
            peripherals.GPIO4,
        );
        {
            use esp_hal::ledc::channel::ChannelIFace;
            _ = buzzer.configure(esp_hal::ledc::channel::config::Config {
                timer: lstimer0,
                duty_pct: 0,
                drive_mode: esp_hal::gpio::DriveMode::PushPull,
            });
        }

        let pull_down = InputConfig::default().with_pull(Pull::Down);
        let buttons = [
            peripherals.GPIO0.degrade(),
            peripherals.GPIO1.degrade(),
            peripherals.GPIO2.degrade(),
            peripherals.GPIO3.degrade(),
        ]
        .map(|pin| Input::new(pin, pull_down));
        #[cfg(feature = "timer-func")]
        let pads = (
            Input::new(peripherals.GPIO5, pull_down),
            Input::new(peripherals.GPIO6, pull_down),
        );

        // R4 pulls it up; no internal pull, which would hold the line high through the 100 kΩ
        // series resistor of the IRQ mod (`pcbs/v5.md`)
        #[cfg(feature = "v5")]
        let pmic_irq = Input::new(
            peripherals.GPIO5,
            InputConfig::default().with_pull(Pull::None),
        );

        let i2c = esp_hal::i2c::master::I2c::new(
            peripherals.I2C0,
            esp_hal::i2c::master::Config::default()
                .with_frequency(esp_hal::time::Rate::from_khz(400)),
        );

        let i2c = match i2c {
            Ok(i2c) => {
                let i2c = i2c
                    .with_sda(peripherals.GPIO8)
                    .with_scl(peripherals.GPIO9)
                    .into_async();

                SharedI2C::new(Some(i2c))
            }
            Err(_) => SharedI2C::new(None),
        };

        Board {
            timg0,
            timg1,
            #[cfg(not(feature = "timer-func"))]
            uart1: peripherals.UART1,
            wifi,
            bt,
            aes,
            flash,
            sw_interrupt,

            i2c,

            display_rst,
            buzzer,
            #[cfg(not(feature = "timer-func"))]
            stackmat_rx: peripherals.GPIO20.degrade(),
            buttons,
            #[cfg(feature = "timer-func")]
            pads,
            #[cfg(feature = "v5")]
            pmic_irq,
            #[cfg(feature = "sim")]
            usb_device: peripherals.USB_DEVICE,
        }
    }
}

#[cfg(feature = "v3")]
impl Board {
    pub fn init(peripherals: Peripherals) -> Board {
        use embedded_hal::digital::OutputPin;
        use esp_hal::gpio::{Level, Output};

        let timg0 = TimerGroup::new(peripherals.TIMG0);
        let timg1 = TimerGroup::new(peripherals.TIMG1);
        let uart1 = peripherals.UART1;
        let spi2 = peripherals.SPI2;
        let spi_dma = peripherals.DMA_CH0;
        let adc1 = peripherals.ADC1;
        let wifi = peripherals.WIFI;
        let bt = peripherals.BT;
        let aes = peripherals.AES;
        let flash = peripherals.FLASH;
        let sw_interrupt = peripherals.FROM_CPU_INTR0;

        let sck = peripherals.GPIO4.degrade();
        let miso = peripherals.GPIO5.degrade();
        let mosi = peripherals.GPIO6.degrade();
        let battery = peripherals.GPIO2;
        let stackmat_rx = peripherals.GPIO20.degrade();

        let button_input = Input::new(
            peripherals.GPIO3,
            InputConfig::default().with_pull(Pull::Down),
        );

        let shifter_data_pin = Output::new(peripherals.GPIO10, Level::Low, Default::default());
        let shifter_latch_pin = Output::new(peripherals.GPIO1, Level::Low, Default::default());
        let shifter_clk_pin = Output::new(peripherals.GPIO21, Level::Low, Default::default());

        let adv_shift_reg = adv_shift_registers::AdvancedShiftRegister::<2, _>::new(
            shifter_data_pin,
            shifter_clk_pin,
            shifter_latch_pin,
            0,
        );
        static SHIFT_REG: static_cell::StaticCell<
            adv_shift_registers::AdvancedShiftRegister<2, Output<'static>>,
        > = static_cell::StaticCell::new();
        let adv_shift_reg = SHIFT_REG.init(adv_shift_reg);

        let mut backlight = adv_shift_reg.get_pin_mut(1, 1, false);
        _ = backlight.set_high();

        let buttons_shifter = adv_shift_reg.get_shifter_mut(0);
        let lcd = adv_shift_reg.get_shifter_mut(1);

        let mut cs = adv_shift_reg.get_pin_mut(1, 0, true);
        _ = cs.set_high();

        Board {
            timg0,
            timg1,
            uart1,
            spi2,
            spi_dma,
            adc1,
            wifi,
            bt,
            aes,
            flash,
            sw_interrupt,

            miso,
            mosi,
            sck,
            cs,

            battery,
            stackmat_rx,
            button_input,

            buttons_shifter,
            lcd,
            #[cfg(feature = "sim")]
            usb_device: peripherals.USB_DEVICE,
            #[cfg(feature = "sim")]
            matrix_ack: Input::new(peripherals.GPIO7, InputConfig::default()),
        }
    }
}
