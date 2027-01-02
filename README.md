# NL Weather

![GitHub Release](https://img.shields.io/github/v/release/PaulVanSchayck/ha-nl-weather)

**NL Weather** is a Home Assistant integration that provides weather forecasts, observations, 
precipitation (e.g. rain) radar, precipitation nowcast graph and warnings in The Netherlands — using open data 
directly fetched from KNMI (the Royal Netherlands Meteorological Institute).

![Screenshot of NL Weather](images/nl-weather.png "NL Weather integration")

_Using default cards and radar in bright color theme. Nowcast graph plotted using ApexCharts_

![Screenshot of NL Weather with dark mode radar](images/nl-weather-dark.png "NL Weather integration")

_In this screenshot the custom card [Weather Forecast Extended](https://github.com/Thyraz/weather-forecast-extended) 
is used to display the forecast and nowcast. For the radar image the “Picture with entity” card is used._ 

## Features

- Integration as a Home Assistant `weather` entity provider
  - Combined `weather` entity per location that merges observations and forecast data
  - Separate observations and forecast `weather` entities are still available for advanced use
- Can have multiple configurable locations (limited to the Netherlands) with
  - Current weather observations (temperature, humidity, wind, etc.)  
  - Weather forecast (hourly/daily)
  - Weather warnings (issued by KNMI)
- Precipitation / rain radar and forecast graph (2 hours into future)
  - Can mark home location on the radar image
  - Radar has a dark and light color theme 
  - Precipitation nowcast and binary sensor when precipitation is predicted
- Weather observations can be fetched in two modes
  1. Manually select a weather station
  2. Automatically fetch the closest observations from one or more weather station
- Data fetched directly from official KNMI APIs
  - Requires account at KNMI Data Platform
  - Uses KNMI's MQTT Notification Service to reduce polling

## Installation

### Via HACS (recommended)

1. Ensure you have [HACS](https://www.hacs.xyz/) installed in your Home Assistant.
2. Search for **NL Weather** and install.  
3. Restart Home Assistant if required.

### Manual Installation

If you prefer manual install (or HACS is not available):

1. Download or clone this repository.  
2. Copy the folder `custom_components/nl_weather` to your Home Assistant `custom_components/` directory.  
3. Restart Home Assistant.

## Configuration

After adding the integration you'll first need to configure your API keys.

### Step 1. Connect to KNMI Data Platform APIs

You can get API keys from the [KNMI Developer Portal](https://developer.dataplatform.knmi.nl/). Register an account through the [registration form](https://developer.dataplatform.knmi.nl/register) and then go the [API Catalog](https://developer.dataplatform.knmi.nl/apis) to request API keys for the following services:

1. EDR API
2. Web Map Service (WMS)
3. Notification Service

You'll receive copies of all keys via e-mail as well. Be sure to store them as there is no way to revoke them after requesting them.

> [!IMPORTANT]
> The API keys you receive look very similar for all services. This is correct. The end and beginning of the keys will be the same, but the middle does differ. 

### Step 2. Add the integration and enter your API keys
Add the integration via **Settings → Devices & Services → Add Integration → NL Weather** 

> [!TIP]
> If the integration does not show up after installing via HACS or copying manually — try clearing browser cache, restart Home Assistant again, and verify that the folder structure is correct (i.e. `custom_components/nl_weather/…`).

A form is shown where you can enter your API keys for:

1. EDR API
2. Web Map Service (WMS)
3. Notification Service (MQTT)

### Step 3. Configure a weather location 

To start receiving weather observations and forecasts, add a location: 
**Settings → Devices & services → NL Weather → Add location**

Enter (or modify) the GPS coordinates of your location. Weather warnings are shown when the coordinates of your location lie inside a KNMI warning area.

## Usage

The integration creates the following entities for each configured location:

### Weather entities

- `weather.weer_{location}` combined weather entity
  - Uses observations for current values when available
  - Falls back to forecast when observations are missing
  - Supports `get_minute_forecast` for precipitation nowcast
  - Daily forecast includes the expected hours of sunshine as `sunshine_hours`
- `weather.weer_{location}_observations` for current weather observations
- `weather.weer_{location}_forecast` for the weather forecast
  - Also supports the service call `get_minute_forecast` to get the precipitation nowcast.

By default, the combined `weather.weer_{location}` entity is intended as the primary weather entity.
The separate observations and forecast entities remain available and can be enabled when needed.

### Sensor entities

![Screenshot of precipitation nowcast](images/sensors.png "Precipitation Nowcast")

- Weather warnings
  - Weather warning text (with attributes, see below)
  - Active-warning count
  - Active-warning level
  - Active warning binary sensor
  - Warning expected binary sensor (a warning at your location has been announced, but is not active yet)
  - All warnings sensor (not only at your location)
- Forecast temperature sensors for today's and tomorrow's highs and lows
- Precipitation forecast binary sensor 
  - Nowcast graph data stored as a sensor attribute `forecast` (in mm/h)
  - Nowcast predicts two hours into the future
- Heat force index (hittekracht) for now and today
  - Index of the Wet Bulb Globe Temperature.
  - See https://www.knmi.nl/kennis-en-datacentrum/uitleg/hittekracht
  - These are forecasted values and not based on measurements
- Observations
  - Temperature (air at 1.5 m and 10 cm and soil at -10 cm)
  - Relative humidity
  - Dew point
  - Visibility
  - Air pressure at mean sea level
  - Wind speed
  - Wind gusts
  - Wind direction (in degrees and cardinal)
  - Cloud coverage
  - Cloud ceiling
  - Sunshine duration
  - Solar radiation 
- Observation time, station distance, and station name as diagnostic sensors

Available observation sensors depend on the selected weather station. Airport stations usually provide the most complete set of measurements. More information about observations can be found in [KNMI documentation](https://dataplatform.knmi.nl/dataset/docs/10-minute-in-situ-meteorological-observations-1-0).

### Weather warnings

All active and upcoming weather warnings are plotted on an image entity `image.waarschuwingenkaart`.

![Screenshot of weather warnings picture entity](images/warnings.png "Warnings picture entity")

The weather warning sensor exposes the first warning at your location as its state. Active warnings come first, then all non-active warnings. All warnings are available in the `alerts` attribute as dictionaries with `code`, `condition`, `description`, `details`, `headline`, `onset` and `expires`. The `condition` value is a Home Assistant weather condition. 

There are separate active-warning count and active-warning level sensors, an active-warning binary sensor and a warning-expected binary sensor.

The "All warnings" sensor on the "Waarschuwingenkaart" device has the same state and attributes, but contains all warnings in the Netherlands, also those that are not at your location.

This markdown card renders every warning as a separate block. You can use the entity `sensor.waarschuwingen_all_warnings` to have all warnings in the Netherlands, or `sensor.weer_home_warnings` to 
only list local warnings.

![Screenshot of weather warnings rendered in a markdown card](images/weather-alerts-markdown.png "Weather warnings in a markdown card")


```yaml
type: markdown
content: |
  {% set alerts = state_attr('sensor.waarschuwingen_all_warnings', 'alerts') %}
  {% set titles = {'red': 'Code rood', 'orange': 'Code oranje', 'yellow': 'Code geel'} %}
  {% set levels = {'red': 'error', 'orange': 'warning', 'yellow': 'info'} %}
  {% macro dutch_time(value) -%}
    {%- set date_time = as_local(as_datetime(value)) -%}
    {%- set day_offset = (date_time.date() - now().date()).days -%}
    {%- if day_offset == 0 -%}
      vandaag {{ date_time.strftime('%H:%M') }}
    {%- elif day_offset == 1 and date_time.strftime('%H:%M') == '00:00' -%}
      vannacht om 00:00
    {%- elif day_offset == 1 -%}
      morgen {{ date_time.strftime('%H:%M') }}
    {%- elif day_offset == 2 -%}
      overmorgen {{ date_time.strftime('%H:%M') }}
    {%- else -%}
      {{ date_time.strftime('%d-%m %H:%M') }}
    {%- endif -%}
  {%- endmacro %}
  {% if alerts is not list %}
  Error: Entity does not exist or has no alerts attribute
  {% elif alerts | count > 0 %}
    {% for alert in alerts %}
    {% set code = alert.code | lower %}
      {% set warning_title = titles.get(code) %}
      {% set title = warning_title ~ ': ' ~ alert.headline %}
      {% set level = levels.get(code) %}
  <ha-alert alert-type="{{ level }}" title="{{ title }}">
    <small><i>Van {{ dutch_time(alert.onset) }} tot {{ dutch_time(alert.expires) }}</i></small>
    <br>
    {{ alert.description | trim }}
  </ha-alert>
    {% endfor %}
  {% else %}
  <ha-alert alert-type="success" title="Waarschuwingen">
    Geen waarschuwingen
  </ha-alert>
  {% endif %}
```

### Which weather station is being used?

When using automatic station selection, observation values can come from multiple nearby stations (per parameter). In that case:

- Station name shows all contributing stations, ordered by how often they were used
- Station distance shows the distance that was used most often
- Observation time shows the most frequent observation timestamp among contributing stations

This allows you to use the data in automations, dashboards, and scripts just like with any other weather integration. The name(s) of the station(s) in use is available as diagnostic sensor.

### Rendering the precipitation nowcast graph

Home Assistant lacks a way to directly render the precipitation nowcast graph.
The data for the graph is available in two ways:

1. As service call `get_minute_forecast` to the `weather.weer_{location}_forecast` entity.
    - This has been pruned to only include data from now onwards up to two hours into the future
    - At a minute interval
2. As `forecast` attribute to the `binary_sensor.weer_{location}_precipitation_forecasted` sensor.
    - Use the HA Developer Tools to inspect the sensor
    - This contains also data from the past
    - At a 5 minute interval, as the API provides.

There are a few good ways to render a graph from this.

1. Using [Weather Forecast Extended](https://github.com/Thyraz/weather-forecast-extended), 
which makes use of the `get_minute_forecast` service. Refer to the configuration of that card, how to setup the nowcast entities. 
2. Making use of [ApexCharts Card](https://github.com/RomRider/apexcharts-card) and render the data from the sensor. This is an example configuration:

```yaml
type: custom:apexcharts-card
experimental:
  color_threshold: true
graph_span: 3h
span:
  start: hour
  offset: "-30m"
yaxis:
  - max: ~10
now:
  show: true
  label: Now
series:
  - entity: binary_sensor.weer_home_precipitation_forecasted
    unit: mm/h
    type: area
    opacity: 0.3
    stroke_width: 1
    color: gray
    color_threshold:
      - value: 0
        color: lightblue
      - value: 1
        color: blue
      - value: 3
        color: orange
      - value: 7
        color: red
    data_generator: |
      const data = entity.attributes.forecast || [];
      return data.map(p => [
        new Date(p.datetime).getTime(),
        p.precipitation ?? 0
      ]);
```

To make something like this:

![Screenshot of precipitation nowcast](images/nowcast.png "Precipitation Nowcast")

3. Making use of [Plotly Graph Card](https://github.com/dbuezas/lovelace-plotly-graph-card) and render the data from the sensor. This is an example configuration:

```yaml
type: custom:plotly-graph
title: Precipitation nowcast
fn: |
  $fn ({ hass, vars }) => {
    const forecast = hass.states['binary_sensor.weer_home_precipitation_forecasted']?.attributes?.forecast || [];

    vars.x = forecast.map(p => new Date(p.datetime).getTime());
    vars.y = forecast.map(p => p.precipitation ?? 0);
  }
layout:
  yaxis:
    title:
      text: mm/h
    rangemode: tozero
  xaxis:
    tickformat: "%H:%M"
config:
  displayModeBar: false
entities:
  - entity: ""
    name: Precipitation
    x: $ex vars.x
    "y": $ex vars.y
    type: scatter
    mode: lines
    fill: tozeroy
```

To make something like this:

![Screenshot of precipitation nowcast using Plotly Graph Card](images/nowcast-plotly.png "Precipitation Nowcast using Plotly Graph Card")

### Creating a precipitation forecasted sensor with custom thresholds

The default `binary_sensor.weer_{location}_precipitation_forecasted` will trigger at any precipitation (e.g 0.1 mm/h) up to two hours in the future. 
If you like a higher precipitation threshold or a shorter time horizon, you can add this templated binary sensor in your `configuration.yaml`:

```yaml
template:
  - binary_sensor:
      - name: "Precipitation forecasted (at least 2 mm/h in next 15 minutes)"
        unique_id: weer_home_precipitation_forecasted_threshold
        state: >
          {% set threshold = 2 %}
          {% set now = now() %}
          {% set cutoff = now + timedelta(minutes=15) %}
          {% set nowcast = state_attr('binary_sensor.weer_home_precipitation_forecasted','forecast') or [] %}
          {% set ns = namespace(rain=false) %}
          {% for p in nowcast %}
            {% if now < as_datetime(p.datetime) <= cutoff and (p.precipitation | default(0)) > threshold %}
              {% set ns.rain = true %}
            {% endif %}
          {% endfor %}
          {{ ns.rain }}
```

## Contributing

Contributions, bug reports, feature requests are welcome. Feel free to open an issue or submit a pull request.  

## License

Apache License, Version 2.0 

## Disclaimer

Forecast, weather observations, radar and weather warnings provided by Koninklijk Nederlands Meteorologisch Instituut (KNMI) 
licensed under CC-BY 4.0 
 
## Discussion

For further help or discussion you can use 
[this Home Assistant Community Forum thread](https://community.home-assistant.io/t/nl-weather-integration-forecast-observations-rain-radar-and-warnings/967610).


---

Thank you for using **NL Weather**! If you like it, please consider starring the repo ⭐  
