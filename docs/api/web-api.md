# reCamera WEB API

> 来源：产品团队飞书规格文档《reCamera WEB API》，导出日期 2026-12-25。
> 本文是设备官方 Web 后端（`/cgi-bin/entry.cgi`）的 HTTP API 规格，涵盖认证、设备信息、实时画面、录制设置、AI 推理、终端和日志、SenseCraft AI 服务、基础文件 API、应用平台 API 等模块。
> 说明：文中 `[图片: …]` 为飞书原文的图片占位标记，图片文件未随本次导出附带；正文内容忠实保留原文，未做翻译或删改。

---

## 通用信息：

**基础URL**：/cgi-bin/entry.cgi

**URL结构：**/cgi-bin/entry.cgi/{api_category}/{resource}/{sub_resource}

**认证方式**: JWT Token (通过Cookie传递)

**内容类型**: application/json

**错误响应：**

当后端获取信息出错或者其他原因无法给出请求信息时按照以下格式给出响应


```json
a
```

**成功响应：**

当操作类接口（例如POST，PUT，DELETE） 返回信息中必须带有code字段，0为成功，非0为出错


```json
{
"code":0,//状态码，成功时固定为0
"message":"success",// 成功时固定，错误时提供错误信息，前端显示
}
```

**错误码分五种，每种错误码有三位：**

**        0.  通用错误格式：xxx**

1. 设备信息部分错误码格式为：10001
  1. 10001 weakPasswd
  2. 10002 Token expire
  3. 10003 A download is already in progress(for firmware-upgrade)
  4. 10004 端口号设置超出范围(FTP)
  5. 10005 端口号已被占用(FTP)
2. 实时画面部分错误码格式为：20001
3. 录制设置部分错误码格式为：30001
4. AI推理部分错误码格式为：40001
5. 终端和日志部分错误码格式为：50001
后端自定义错误码代表含义


**交互数据格式：**

**json数据KEY的命名：首字母代表VALUE数据类型，i代表整型数据，f代表浮点，s代表字符串，l代表列表，d代表字典，KEY采用驼峰命名**


## 认证:


#### 登录

URL:/system/key

请求方法: GET

响应格式: JSON

响应示例


```json
{
"sPublicKey": "-----BEGIN RSA PUBLIC KEY-----\nMIIBCgKCAQEAzEpEqV",
}
```

备注：获得的公钥用于登录密码和修改密码的加密，此接口不会有鉴权

URL:/system/login

请求方法: POST

基于IP锁定

响应格式: JSON

PUT示例


```json
{
"sUserName": "admin",
"sPassword": "password"
}
```

响应示例:


```json
{
"iStatus": 0,Int 登录状态  -3 多次错误限制时间  -1 当前密码错误 0密码正确
"iAuth": 0,Int 认证等级   1 登录成功 0 登录失败2要求修改密码
"sWaittime" 300，   Int 超时时间
"iLoginAttempts"  1    五次进行登录限制
}
```

认证Headers

Cookie: token={jwt_token}

备注：登录成功后会在header中看到设置的cookies，其中token用于后续所有请求的鉴权。所以后续所有请求cookie需要带token


#### 1.1.2 退出登录

URL：/system/logout

请求方法: POST

响应格式: JSON

响应示例：


```json
{
code: 0 //成功为0，其他未失败
message："success"
}
```


## 设备信息


| **URL** | **已实现** | **已测试** | **备注** |
|---|---|---|---|
| /system/device-info | **✓** | **✓** |  |
| /system/time | **✓** | **✓** |  |
| /system/resource-info | **✓** | **✓** |  |
| /network/lan | **✓** | **✓** |  |
| /network/wifi | **✓** | **✓** |  |
| /network/muticast | **✓** | **✓** |  |
| /web/setting | **✓** | **✓** |  |
| /ftp/setting | **✓** | **✓** |  |
| /config/export | **✓** | **✓** |  |
| /config/upload | **✓** | **✓** |  |
| /system/firmware-upgrade | **✓** | **✓** |  |
| /system/reboot | **✓** | **✓** |  |
| /system/factory-reset | **✓** | **✓** |  |
| /system/password | **✓** | **✓** |  |


#### 1.基本信息：

URL：/system/device-info

请求方法：GET

响应格式：JSON


```json
{
    "sSerialNumber":"RC1126B-20240101-001",     String设备序列号
    "sFirmwareVersion":"V1.0.3_20250915",String固件版本
    "sSensorModel": "SC850SL",String sensor板型号
    "sBasePlateModel": "PoE",String底板型号
}
```


#### 2.系统时间：

1）功能：获取系统时间

URL: /system/time

请求方法：GET

响应格式: JSON

响应示例: 


```json
{
    "sMethod": "ntp/manual",//时间获取方式，ntp和手动方式设置
    "dNtpConfig":{
    "sAddress":"",
    "sPort":"99"
    "status": 0// 0 设置成功
    }
    "iTimestamp":13256456,//Int64时间戳，秒级
    "sTimezone":"Asia/Shanghai"//String 时区城市
   
}
```

2）功能：更新系统时间

URL：/system/time

请求方法：PUT

响应格式：JSON

PUT示例：


```json
{
"sMethod": "ntp/manual",//时间获取方式，ntp和手动方式设置
"dNtpConfig":{
"sAddress":"",
"sPort":"99"
}
"iTimestamp": 13256456,//Int64 时间戳，秒级
"sTimezone":"Asia/Shanghai",//String 时区城市
"sTz":"UTC+8",//String 时区
}
```

响应示例：


```json
{
"iTimstemp":13214645643,(long int),Int64时间戳
"sTimezone":"Asia/Shanghai",String 时间城市
"sTz":"UTC+8"String 时区
}
```


#### 3.系统状态

功能：获取CPU NPU占用率

URL：/system/resource-info

请求方法：GET

响应示例：


```json
{
    "iCpuUsage": 17,
    "iNpuUsage": 22,
    "sMem": {
        "iMemTotal": 1.94,
        "iMemUsage": 31,
        "iMemUsed": 0.62
    },
    "sStorage": {
        "iStorageTotal": 11.29,
        "iStorageUsage": 0,
        "iStorageUsed": 0.06
    }
}
```


#### 4.网络信息

功能：获取网络信息

URL：/network/lan   or  /network/wlan

请求方法：GET

响应示例：


```json
{
"dIpv4": {
"sV4Address": "192.168.1.100",IPv4地址
"sV4Gateway": "192.168.1.1",ipv4网关地址
"sV4Method": "static",ip设置方式 manual(手动) dhcp(自动)
"sV4Netmask": "255.255.255.0"ipv4子网掩码
},
"dLink": {
"sDNS1": "8.8.8.8",DNS地址
"sDNS2": "8.8.4.4",DNS地址
"sAddress": "aa:bb:cc:dd:ee:ff",MAC地址
"sInterface": "eth0",网卡设备  eth0   wlan0
"iPower": 1,
"sNicSpeed": "100baseT/Full"网络速度
}
}
```

功能：更新网络信息

URL：/network/lan  or  /network/wlan

请求方法：PUT / POST

PUT示例：


```json
{
    "dIpv4": {
        "sV4Address": "192.168.1.123",
        "sV4Gateway": "192.168.1.1",
        "sV4Method":"dhcp",
        "sV4Netmask": "255.255.255.0"
    }
    "dLink": {
        "sDNS1": "8.8.8.8",DNS地址
        "sDNS2": "8.8.4.4",DNS地址
        "bEnableMethod": true
    }
}
```

响应示例:


```json
{
    "code": 0,
    "message": "SUCCESS TO SET IP",
    "sExpectedIp": "192.168.8.123",  //预期IP 手动设置无此字段
    "sDnsPending": **true   //说明DNS暂未被分配，需要等待**
   
}
```

WiFi

功能：查询WiF状态

URL：/network/wifi-status

请求方法：GET

响应示例：


```json
{
"iPower": 1,Int 是否处于开启状态 1为开启,0为关闭
"iId": 1,Int
"sType": "wifi"String  类型
}
```

功能：WiFi电源控制

URL：/network/wifi-status

请求方法：POST

Param：


| 参数名 | 值 | 备注 |
|---|---|---|
| power | on/off | on为开启电源，off为关闭电源 |

功能：获取WiFi信息

URL：/network/wifi-list

请求方法：GET

响应示例：


```json
[
{
"sBssid": "9a:bb:99:12:1b:61",
"sFlags": "[WPA-PSK-CCMP+TKIP][WPA2-PSK-CCMP+TKIP][ESS]",
"iFrequency": 2412,
"iRssi": -21,
"sSsid": "Freeland2"
"sConnected": "false"// 是否已连接，只能有一个已连接
"sReserved":"false"    // 密码是否已保留，可以多个以保留，如果保留过则可以直接连接
},
{
"sBssid": "f0:b4:29:53:e4:15",
"sFlags": "[WPA2-PSK-CCMP][ESS]",
"iFrequency": 2417,
"iRssi": -23,
"sSsid": "Xiaomi_Youth"
"sConnected": "false"    // 是否已连接，只能有一个已连接
"sReserved":"false"    // 密码是否已保留，可以多个以保留，如果保留过则可以直接连接
},
{
"sBssid": "70:4d:7b:95:47:c0",
"sFlags": "[WPA2-PSK-CCMP][ESS]",
"iFrequency": 2462,
"iRssi": -35,
"sSsid": "asus_test"
"sConnected": "false"    // 是否已连接，只能有一个已连接
"sReserved":"false"    // 密码是否已保留，可以多个以保留，如果保留过则可以直接连接
}
]
```

功能：获取已连接wifi信息
URL：/network/wifi

请求方法：GET

响应示例：


```json
{
"dIpv4": {
"sV4Address": "",
"sV4Gateway": "",
"sV4Method": "",
"sV4Netmask": ""
},
"dLink": {
"iPower": 1,
"sAddress": "46:62:79:E9:B2:02",
"sDNS1": "8.8.8.8",
"sDNS2": "",
"sInterface": "wlan0"
}
}
```

功能：连接WiFi

URL：/network/wifi

请求方法：POST

请求示例：


```json
{
"sSsid": "WiFiBSSID",wifi的唯一标识符非WiFi名
"sPassword": "password123"WiFi密码，暂定明文，根据后端加密方式前端可修改，如果已记住密码或者无密码不需要此字段
}
```

响应示例：


```json
{
"code": 0,  //连接成功  密码错误， 超时，无网络
"message": ""
}
```

功能：忘记WiFi网络

URL：/network/wifi

请求方法：DELETE

Param：


| 参数名 | 值 | 备注 |
|---|---|---|
| Ignore | ssid | WiFi ssid |
| disconnect | ssid | WiFi ssid |


```json
{
"code": 0  //连接成功  密码错误， 超时，无网络
"message": "",
"status": 0 // 0连接成功 -1 超时 ,-2密码错误
}
```


#### 5.HTTP

功能：获取当前HTTP API设置

URL：/web/setting

请求方法：GET

响应示例：


```json
{
"sEnable": true,           // 是否可用
"sApiKey": "adfsfgfvxcvb"  //String 访问密钥
}
```

功能：HTTP API设置

URL：/web/setting

请求方法：POST

请求示例：


```json
{
"sEnable": true,           //是否可用
"sApiKey": "adfsfgfvxcvb"
}
```


#### 6.FTP服务

功能：获取当前FTP服务设置

URL：/ftp/setting

请求方法：GET

响应示例：


```json
{
    "sEnable": true,              //是否可用，
    "sFtpPassword": "Seeeed123.",  //String 端口号
    "sFtpPort": "21",                 //String 用户名
    "sFtpUser": "ftpuser"            //密码原值
}
```

功能：FTP服务设置

URL：/ftp/setting

请求方法：POST

错误码: 10001  密码强度太弱

10004 端口号设置超出范围

10005 端口号已被占用

请求示例：


```json
{
"sEnable":true，//是否可用，
"sFtpPort":  "1234",//String 端口号
"sFtpUser":   "uername",//String 用户名
"sFtpPassword": "adfafadfa"//密码原值
}
```


#### 7.串口配置

功能：获取串口配置，不经过 CGI，鉴权走 JWT

URL：/api/v1/device/serial-port

请求方法：GET

响应示例：


```json
{
    "iBaudrate": 115200,// 波特率，选项：9600, 19200, 38400, 57600, 115200, 230400, 460800, 500000, 576000, 921600
    "sParity": "N",
    "iStopbits": 1,
    "iBytesize": 8
}
```

功能：配置串口，不经过 CGI，鉴权走 JWT

URL：/api/v1/device/serial-port

请求方法：POST

请求示例：


```json
{
    "iBaudrate": 115200, // 支持的波特率：115200,500000,1000000,1500000
    "sParity": "N",
    "iStopbits": 1,
    "iBytesize": 8
}
```


#### 8.配置管理

功能：导出配置

URL：/config/export

请求方法：GET

Content-Type: application/json

响应示例:


```json
{
"size": 7812608,
"url": "/download/config.tar"//http:ip/download/config.tar
}
```

功能：导入配置

URL：/config/upload

请求方法：POST

Content-Type: application/json


#### 9.固件管理

功能：固件更新上传

URL：/system/firmware-upgrade

请求方法：POST

Param:


| 参数名 | 值 | 备注 |
|---|---|---|
| upload-type | resumable/network | resumable为从本地上传附件network为从网络获取更新固件 |

请求示例：
upload-type=network时提供


```json
{
"sReleaseURL": "http://github.com"
}
```

功能: 网络固件下载

请求方法: POST

参数upload-type = network

响应示例:


```javascript
{
"code": 0 //成功为0
"iUpdateAvailable":true,        Int 是否可以更新
"sCurrentVersion": "V1.0.0",String 当前固件版本
"sLatestVersion": "V1.1.0",     String 最新固件版本
"sConfirmToken":   "xxxxxxxxxx",     String 短期验证令牌包
"sUpdating": true
}
```

功能: 确认远程更新

请求方法: POST

参数: upload-type = network

Content-Type: application/json


```json
{
"sConfirmToken": "xxxxxxxxx",String 验证令牌包
}
```

响应示例：


```json
{
"code": 0,                // 成功返回0，错误返回其他错误码
"message":   "可携带相关错误信息",        //
}
```

功能:查看下载进度

URL：/system/firmware-download-progress
请求方法: GET

响应示例：


```json
{
"iCurrent": 589431.0,
"iPercent": 1,
"sStatus": "downloading", // idle
"iTotal": 49219701.0
}
```

功能：查询更新是否成功

URL: /system/update-status

请求方法：GET

响应示例：


```json
{
"sStatus"："success",        //升级是否成功
"sCurrentVersion": "V1.0.5"    //当前固件版本
}
```

功能： 本地固件上传

请求方法: POST

Content-Type: text/plain

content-length:0

参数: upload-type=resumable

响应:

头部信息有: File-Id : 123

请求示例：

功能: 开始上传固件文件

请求方法:POST

Content-Type:text/plain

content-length=524288

content-range: bytes 0-524288

参数: id=123

内容:固件二进制内容

功能: 结束上传

请求方法:POST

Content-Type:text/plain

参数: 

start=123

md5sum=b3312af49a5d59a2533c973695a2267a

响应:


```json
{
"code": 0,                // 成功返回0，错误返回其他错误码
"message":"可携带相关错误信息",        //
}
```


#### 10.重启设备

功能：重启设备

URL：/system/reboot

请求方法：POST

响应:


```json
{
"code": 0,                // 成功返回0，错误返回其他错误码
"message":"可携带相关错误信息",        //
}
```


#### 11.恢复出厂设置

功能：恢复出厂设置

URL：/system/factory-reset

请求方法：POST

备注：此操作需要接口二次交互确认方可完成恢复出厂设置

第一阶段响应：


```json
{
"code": 0,            //成功返回0，错误返回其他错误码
"sConfirmToken":"adfagghvshf",    // 后端生成的一个字符串，需要有时效性,可以设置一分钟或者五分钟
}
```

第二阶段请求示例 ：


```json
{
"sConfirmToken": "adfagghvshf"        // 第一阶段响应的确认码
}
```

第二阶段响应示例：


```json
{
"code": 0,//成功返回0，错误返回其他错误码
"message":"可携带相关错误信息",//
}
```


#### 12.修改密码

功能：修改密码

URL:/system/password

请求方法：PUT

请求示例：


```javascript
{
"sUserName": "admin",
"sOldPassword":"adfafgfga",    String 旧密码，非对称加密值 sha256加密
"sNewPassword":"adfadfzcv"     String 新密码，非对称加密值 sha256加密
}
```

响应示例：


```json
{
"code": 0,                // 成功返回0，错误返回其他错误码
"message":"可携带相关错误信息",        //
}
```


#### 13.HTTPS

功能： 获取HTTPS功能状态

URL:/system/secure

请求方法: GET

响应格式: JSON

响应示例：


```json
{
    "sEnable": true
}
 
```

功能:  打开HTTPs功能

URL:/system/secure

请求方法: POST

请求格式: JSON

请求示例：


```json
{
    "sEnable": true
}
```

响应示例:


```json
{
    "code": 0,
    "message": "Settings applied successfully"
}
```


#### 14.BATTERY

URL:/system/battery

请求方法: GET

响应格式: JSON

响应示例:


```json
{
    "isAttached": true,// 是否使用电池供电
    "displaySteps": 3,// 已有电量格数
    "totalSteps": 5,//电量总格数
    "isCharging": false//是否正在充电
}
```


#### 15.RECOVERY （OTA升级专用 ）

URL:/system/recovery

请求方法:POST

无响应.


#### 16.CHECK

URL:/system/check

请求方法:GET

响应格式:JSON

响应示例:


```json
{
    "bFirst": true//是否首次登录
}
```


#### 17.SSH

URL:/system/ssh

请求方法:GET

响应格式:JSON

响应示例：


```json
{
    "bRunning": true
}
```

URL:/system/ssh

请求方法:POST

请求格式:JSON

请求示例：


```json
{
    "bRunning": true
}
```


#### 18.ADB

功能： 获取ADB功能状态

URL:/system/adb

请求方法: GET

响应格式: JSON

响应示例：


```json
{
    "bEnable": true
}
 
```

功能:  打开ADB功能

URL:/system/adb

请求方法: POST

请求格式: JSON

请求示例：


```json
{
    "bEnable": true
}
```

响应示例:


```json
{
    "code": 0,
    "message": "Settings applied successfully"
}
```

URL:/network/wifi-internet

请求方法:POST

请求格式:JSON

{

  "code": 0,

  "iAgeSec": 0,

  "sDetail": "223.5.5.5:53",

  "sState": "reachable"

}


#### **19.firmware-download-cancel**

URL:/system/firmware-download-cancel

请求方法:POST

请求格式:JSON

响应示例：


```json
{
    "code":0,
    "message":"Download cancelled"
}
```


## 实时画面


| URL | 已实现 | 已测试 | 备注 |
|---|---|---|---|
| /video/{stream_id}/encode |  |  |  |
| /video/osd/cfg | ✓ | ✓ |  |
| /video/{stream_id}/stream |  |  |  |
| /audio/<id> |  |  |  |
| /image/0 | ✓ | ✓ |  |
| /image/0/video-adjustment | ✓ | ✓ |  |
| /image/0/night-to-day | ✓ | ✓ |  |
| /image/0/scene | ✓ | ✓ | 退出编辑后不还原，等待新固件, |
| /image/0/scene-save | ✓ | ✓ |  |
| /image/0/{scene_id}/adjustment | ✓ | ✓ | 修改锐度无变化 |
| /image/0/{scene_id}/exposure | ✓ | ✓ | 调整增益值无变化 |
| /image/0/{scene_id}/white-blance | ✓ | ✓ | 手动模式调整色温无效果 |
| /image/0/{scene_id}/blc | **✓** | ✓ | 有时不生效，更改后会导致其他修改不再生效 |
| /image/0/{scene_id}/enhancement | **✓** | ✓ | 调整无变化 |


### 视频设置

**URL结构：**/video/{stream_id}/{specific}

stream_id 

- **0 :  主码流**
- **1： 子码流**
specific 分类


| URL | 说明 |
|---|---|
| /video/0/encode | 主码流视频编码配置 |
| /video/0/stream | 主码流视频推流配置 |


#### 1.1 视频编码

功能：获取视频流编码配置

URL：/video/{stream_id}/encode

请求方法：GET

响应示例：


```json
{
"id": 0,//0=主码流，1=子码流
"sStreamType": "mainStream", //, 码流类型/逻辑名称（mainStream / subStream)
"iEnabled": 1, // 0=关闭, 1=开启
"sResolution": "3840*2160",//编码输出分辨率（宽*高）
"sOutputDataType": "H.265",//编码输出类型、编码标准,H.264、H.265
"sFrameRate": "30",//帧率
"iMaxRate": 8192,//最大码率（kbps）
"iGOP": 60,// GOP(Group of Pictures)长度,即 I 帧间隔,
"sRCMode": "VBR",//Rate Control Mode , 码率控制模式； CBR: 固定码率, VBR: 可变码率
"sRCQuality": "highest"// 可变码率时，质量等级highest / high / medium / low
}
```

功能：配置视频流编码参数

URL：/video/{stream_id}/encode

请求方法：PUT

配置内容：


```json
{
"id": 0, //  0=主码流，1=子码流
"sStreamType": "mainStream", //, 码流类型/逻辑名称（mainStream / subStream)
"iEnabled": 1, // 0=关闭, 1=开启
"sResolution": "3840*2160", //编码输出分辨率（宽*高, 最大为3840*2160，最小宽和高为384，可以为正方形
"sOutputDataType": "H.265", // 编码输出类型、编码标准, H.264、H.265
"sFrameRate": "30", //帧率1~120
"iMaxRate": 8192, // 最大码率（kbps）范围:[3,200000]
"iGOP": 60, // GOP(Group of Poctures)长度, 即 I 帧间隔,1~120
"sRCMode": "VBR", //Rate Control Mode , 码率控制模式； CBR: 固定码率, VBR: 可变码率
"sRCQuality": "highest" // 可变码率时，质量等级  highest / high / medium / low
}
```


#### 1.2 推流

功能：获取视频流推流配置

URL：/video/{stream_id}/stream

请求方法：GET

响应示例：


```json
{
//rtsp
"rtsp": {
"iEnabled": 1, // 0=关闭, 1=开启
"sURL":""
"iAuthType": 0, //0-关闭1-开启
"sUserName": "admin",
"sPassword": "admin"
},
//rtmp
"rtmp": {
"iEnabled": 1, // 0=关闭, 1=开启
"sURL": "rtmp://xxx", //推流地址，不需要
},
//onvif
"onvif": {
"iEnabled": 1, // 0=关闭, 1=开启
"iAuthType": 0, //0-关闭 1-开启
"sUserName": "admin",
"sPassword": "admin"
}
//multicast
"muticast": {
"iEnabled": 1, // 0=关闭, 1=开启
"sAddress": "224.1.1.1",
"sPort": "8868"
}
}
```

功能：配置视频流推流

URL：/video/{stream_id}/stream

请求方法：POST

数据内容：


```json
{
//rtsp
"rtsp": {
"iEnabled": 1, // 0=关闭, 1=开启
"iAuthType": 0, //0-关闭 1-开启
"sUserName": "admin",
"sPassword": "admin"
},
//rtmp
"rtmp": {
"iEnabled": 1, // 0=关闭, 1=开启
"sURL": "rtmp://xxx", //推流地址
},
//onvif
"onvif": {
"iEnabled": 1, // 0=关闭, 1=开启
"iAuthType": 0, //0-关闭 1-开启
"sUserName": "admin",
"sPassword": "admin"
}
//multicast
"muticast": {
"iEnabled": 1, // 0=关闭, 1=开启
"sAddress": "224.1.1.1",  // 224.0.0.0 到 239.255.255.255
"sPort": "8868"
}
}
```

注意事项:

6. 配置推流时，以上推流只能一个使能
7. 子码流配置onvif 无效
8. 设备RTSP 服务只有一个鉴权信息
(1) 如果主码流和子码流开启了RTSP 推流,  子码流RTSP的鉴权会使用主码RTSP流的鉴权信息

(2) 如果主码流配置了onvif ， 子码流配置了RTSP 推流， 由于onvif 拉流使用的是rtsp， 主码流也会开启rtsp， 主码流和子码流的rtsp 鉴权信息统一使用onvif的
(3) 如果主码流配置了RTMP， 子码流配置了RTSP， 那子码流的RTSP 使用他自己的鉴权信息。


### 2 OSD 文本、推理结果、遮盖设置

功能：获取视频流OSD 绘制参数

URL：/osd/cfg

请求方法：GET

响应示例：


```json
{
"attribute": {
"iOSDFontSize": 64, // 字体大小，取值:0, 16, 32, 48, 64, 其中0表示自适应
"sOSDFrontColor": "fff799", // 字体颜色，格式为RGB的十六进制表示法，例如：红色为"ff0000"
"sOSDFrontColorMode": 1 // 字体颜色模式, 0=黑白自动, 1=自定义
},
"channelNameOverlay": {
"iEnabled": 1,  // 0=关闭, 1=开启
"iPositionX": 0.528, // 字体位置X坐标相对画面的相对位置,
"iPositionY": 0.458, // 字体位置Y坐标相对画面的相对位置
"sChannelName": "reCamera 1126B" // 通道名称
},
"dateTimeOverlay": {
"iEnabled": 1, // 0=关闭, 1=开启
"iDisplayWeekEnabled": 1, // 0=不显示星期, 1=显示星期
"iPositionX": 0.05, // 字体位置X坐标相对画面的相对位置
"iPositionY": 0.244, // 字体位置Y坐标相对画面的相对位置
"sDateStyle": "CHR-YYYY-MM-DD", // 日期格式, "CHR-YYYY-MM-DD", "CHR-DD-MM-YYYY", "CHR-MM-DD-YYYY", "NUM-YYYY-MM-DD", "NUM-DD-MM-YYYY", "NUM-MM-DD-YYYY"
"sTimeStyle": "24hour" // 时间格式, "12hour", "24hour"
},
"SNOverlay": { // 设备读取自己的SN信息
"iEnabled": 1, // 0=关闭, 1=开启
"iPositionX": 0.050, // 字体位置X坐标相对画面的相对位置
"iPositionY": 0.244 // 字体位置Y坐标相对画面的相对位置
},
"inferenceOverlay": {
"iEnabled": 1, // 0=关闭, 1=开启
},
"maskOverlay": {
"iEnabled": 1, // 0=关闭, 1=开启
"privacyMask": [
{
"id": 0,           // 遮挡区域ID
"iMaskHeight": 0.77, // 遮挡区域相对画面的高度，
"iMaskWidth": 0.213, // 遮挡区域相对画面的宽度，
"iPositionX": 0.53,  // 遮挡区域左上角X坐标相对画面的相对位置，
"iPositionY": 0.380 // 遮挡区域左上角Y坐标相对画面的相对位置，
}
]
}
}
```

功能：配置OSD 绘制参数

URL：/osd/cfg

请求方法：POST

数据内容举例，全部配置


```json
{
        "attribute": {
                "iOSDFontSize": 64, // 字体大小，取值:0, 16, 32, 48, 64, 其中0表示自适应
                "sOSDFrontColor": "fff799", // 字体颜色，格式为RGB的十六进制表示法，例如：红色为"ff0000"
                "sOSDFrontColorMode": 1 // 字体颜色模式, 0=黑白自动, 1=自定义
        },
        "channelNameOverlay": {
                "iEnabled": 1, // 0=关闭, 1=开启
                "iPositionX": 0.528, // 字体位置X坐标相对画面的相对位置，值范围0~1
                "iPositionY": 0.458, // 字体位置Y坐标相对画面的相对位置，值范围0~1
                "sChannelName": "reCamera 1126B" // 通道名称
        },
        "dateTimeOverlay": {
                "iEnabled": 1, // 0=关闭, 1=开启
                "iDisplayWeekEnabled": 1, // 0=不显示星期, 1=显示星期
                "iPositionX": 0.05, // 字体位置X坐标相对画面的相对位置，值范围0~1
                "iPositionY": 0.244, // 字体位置Y坐标相对画面的相对位置，值范围0~1
                "sDateStyle": "CHR-YYYY-MM-DD", // 日期格式, "CHR-YYYY-MM-DD", "CHR-DD-MM-YYYY", "CHR-MM-DD-YYYY", "NUM-YYYY-MM-DD", "NUM-DD-MM-YYYY", "NUM-MM-DD-YYYY"
                "sTimeStyle": "24hour" // 时间格式, "12hour", "24hour"
        },
        "SNOverlay": { // 设备读取自己的SN信息
                "iEnabled": 1, // 0=关闭, 1=开启
                "iPositionX": 0.050, // 字体位置X坐标相对画面的相对位置，值范围0~1
                "iPositionY": 0.244 // 字体位置Y坐标相对画面的相对位置，值范围0~1
        },
        "inferenceOverlay": {
                "iEnabled": 1, // 0=关闭, 1=开启
        },
        "maskOverlay": {
                "iEnabled": 1, // 0=关闭, 1=开启
                "privacyMask": [{
                        "id": 0, // 遮挡区域ID
                        "iMaskHeight": 0.77, // 遮挡区域相对画面的高度，值范围0~1
                        "iMaskWidth": 0.213, // 遮挡区域相对画面的宽度，值范围0~1
                        "iPositionX": 0.53, // 遮挡区域左上角X坐标相对画面的相对位置，值范围0~1
                        "iPositionY": 0.380 // 遮挡区域左上角Y坐标相对画面的相对位置，值范围0~1
                }]
        }
}
```

备注说明:

9. 时间显示上， 对应显示星期几是用中文还是英文， 经过沟通之后，统一为英文
10. 遮盖最多配置6个

### 音频设置


#### 3.2.1 流音频编码配置

功能：获取音频编码相关信息， URL 中的id 0: 主码流的音频， 1:子码流的音频

URL：/audio/<id>

请求方法：GET

响应示例：


```json
{
"iEnable":1,//Int32使能音频编码
"iBitRate":64000,//Int32码率BPS, 当G711A/G711U编码格式时， 码率固定为64000
"sEncodeType": "G711A"// String 编码格式，G711A/G711U
}
```

功能： 配置音频， URL 中的id 0: 主码流的音频， 1:子码流的音频

URL：/audio/<id>

请求方法：POST

示例：

注意： 每个字段可以单独发送修改


```json
{
"iEnable":1,  //Int32 使能音频编码
"iBitRate": 64000, //Int32 码率BPS， 当G711A/G711U编码格式时， 码率固定为64000
"sEncodeType": "G711A" // String 编码格式，G711A/G711U
}
```


[图片: GJkYb21YIoPRX7x3lFHcimi3nAd]


#### 3.2.2 存储频编码配置

功能：获取存储音频编码

URL：/audio/storage

请求方法：GET

响应示例：


```json
{
"iEnable":1,  //Int32 使能音频编码
"iBitRate":"64000", //Int32 码率BPS,8000~128000
"sEncodeType": "MP3" // String 编码格式，MP3
}
```

功能： 配置存储音频编码

URL：/audio/storage

请求方法：POST

示例：

注意： 每个字段可以单独发送修改


```json
{
"iEnable":1,  //Int32 使能音频编码
"iBitRate": "64000", //Int32 码率BPS, 32000~128000
"sEncodeType": "MP3" // String 编码格式，MP3
}
```


### 图像设置

**URL结构：**/image/{cam_id}/{scene_id}/{specific}

cam_id: 摄像头ID， 当前固定为0 

scene_id: 场景ID, 0=通用，1=白天，2=晚上

specific：adjustment/exposure/white-blance/blc/enhancement


| URL | 说明 |
|---|---|
| /image/0 | 当前画面的所有配置, 配置画面所有参数 （退出指定场景配置） |
| /image/0/video-adjustment | 视频流显示调整，镜像，旋转   ( 单独按钮保存) |
| /image/0/night-to-day | 日夜参数  ( 单独按钮保存) |
| /image/0/scene | 编辑指定场景，切换进入（开启指定场景配置） |
| /image/0/scene-save | 保存场景配置（且退出指定场景配置） |
| /image/0/{scene_id}/adjustment | 图像基础调节: 亮度，对比度，饱和度，锐度，色调 ( PUT 请求配置不保存) |
| /image/0/{scene_id}/exposure | 图像曝光调节: 曝光时间等等  ( PUT 请求配置不保存) |
| /image/0/{scene_id}/white-blance | 图像白平衡调节:   ( PUT 请求配置不保存) |
| /image/0/{scene_id}/blc | 背光  ( PUT 请求配置不保存) |
| /image/0/{scene_id}/enhancement | 图像增强  ( PUT 请求配置不保存) |
| ~~/image/0/{scene_id}/af~~ | ~~对焦  ( PUT 请求配置不保存)~~ |

实时画面配置逻辑

实时画面配置逻辑

1. 用户进入显示设置时，调用GET /image/0接口, 获取当前的所有配置, (设备将退出'指定场景实时配置模式', 关闭定时器)

2. 需要编辑指定场景参数时, 调用 /image/0/scene接口，设备进入'指定场景实时配置模式'(关闭自动切换和定时切换等功能, 并加载指定的场景的的配置参数), 后端开一个5min 的定时器, 5min没有任何操作, 退出'指定场景实时配置模式'

3. 用户调整画面时, 调用 /image/0/{scene_id}/{specific} API 修改, 配置保存, 画面将实时生效;

4. 用户调整结束之后，调用 /image/0/scene 接口, 设备退出'指定场景实时配置模式'（关闭定时器, 开启自动切换和定时切换等功能）

5. 恢复默认值时, 调用POST /image/0 接口，web 填充相应的默认值, 设备退出'指定场景实时配置模式', 然后配置各个参数


#### 3.0 视频画面所有参数

功能：获取当前画面ISP 参数

URL:/image/0

请求方法：GET

请求示例：


```json
{
"id": 0, // 摄像头通道ID（0 表示第一个摄像头）
"videoAdjustment": { // 图像方向与防频闪
"iImageRotation": 90, // 旋转角度：0/90/180/270，用于传感器安装方向
"sImageFlip": "close", // 镜像翻转：close=无；mirror=水平；flip=垂直；centrosymmetric=水平+垂直
"sPowerLineFrequencyMode": "NTSC(60HZ)" // 防闪频率：PAL(50HZ)=50Hz地区；NTSC(60HZ)=60Hz;
},
"nightToDay": { // 昼夜切换与补光
"iMode":0, // 转换模式, 0=自动转换, 1=定时转换, 2=保持不变
"iNightToDayFilterLevel":2, // 切换阈值灵敏度,自动转换模式使用,0=高，1=中，2=低
"iNightToDayFilterTime": 5, // 切换滞后时间(s) 防抖,自动转换模式使用,1~60s
"iDawnTime":28800, // 晨曦时间(秒),定时转换模式使用,0~86400s
"iDuskTime":64800, // 黄昏时间(秒),需要大于iDawnTime时间，定时转换模式使用,0~86400s
"iProfileSelect": 0 // 配置文件选择, 保持不变模式使用, 0=通用, 1=白天, 2=夜晚
"iProfileCur": 0 // 当前使用的profile配置
},
"profile": [//0=通用, 1=白天, 2=夜晚
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "auto" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode":0// 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
},
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "manualWhiteBalance" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode": 0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
},
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "manualWhiteBalance" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode":  0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
}
]
}
```

注意: 设备会调用  rk_param_reload() 函数恢复默认的设置

功能：配置画面参数

URL:/image/0

请求方法：POST

请求示例：


```json
{
"id": 0, // 摄像头通道ID（0 表示第一个摄像头）
"videoAdjustment": { // 图像方向与防频闪
"iImageRotation": 90, // 旋转角度：0/90/180/270，用于传感器安装方向
"sImageFlip": "close", // 镜像翻转：close=无；mirror=水平；flip=垂直；centrosymmetric=水平+垂直
"sPowerLineFrequencyMode": "NTSC(60HZ)" // 防闪频率：PAL(50HZ)=50Hz地区；NTSC(60HZ)=60Hz;
},
"nightToDay": { // 昼夜切换与补光
"iMode":0, // 转换模式, 0=自动转换, 1=定时转换, 2=保持不变
"iNightToDayFilterLevel": 2, // 切换阈值灵敏度,自动转换模式使用,0=高，1=中，2=低
"iNightToDayFilterTime": 5, // 切换滞后时间(s) 防抖,自动转换模式使用,1~60s
"iDawnTime":28800, // 晨曦时间(秒),定时转换模式使用,0~86400s
"iDuskTime":64800, // 黄昏时间(秒),需要大于iDawnTime时间，定时转换模式使用,0~86400s
"iProfileSelect": 0 // 配置文件选择, 保持不变模式使用, 0=通用, 1=白天, 2=夜晚
"iProfileCur": 0 // 当前使用的profile配置
},
"profile": [//0=通用, 1=白天, 2=夜晚
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "auto" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode": 0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
},
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "manualWhiteBalance" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode": 0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
},
{
"imageAdjustment": { // 基础后处理调节
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
},
"exposure": { // 曝光控制
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
},

"BLC": { // 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
},
"whiteBlance": { // 白平衡控制
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle": "manualWhiteBalance" // 可取的值为: auto,manual,daylight, streetlamp, outdoor
},
"imageEnhancement": { // 增强算法
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode":  0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
}
]
}
```


#### 3.1 切换场景

3.1.1 手动切换场景进入编辑模式

URL:/image/0/scene

请求方法：PUT

请求示例：


```json
{
"iProfile": 0 //-1退出 指定场景实时配置模式,0、1、2进入指定场景实时配置模式
}
```

web 提示用户提示切换到指定场景，方便实时渲染出调整之后的画面


##### 3.1.2 当前当前场景编辑状态

URL:/image/0/scene

请求方法：GET

请求示例：


```json
{
"iProfile": 0 //-1退出 指定场景实时配置模式,0、1、2进入指定场景实时配置模式
}
```


#### 3.2 视频画面调节

URL:/image/0/video-adjustment

请求方法：PUT

请求示例：


```json
{
"iImageRotation": 90,  //旋转, 0, 90, 180, 270
"sImageFlip": "close", //镜像/翻转方式, close, mirror（水平）, flip（上下）, centrosymmetric(水平+垂直都翻)
"sPowerLineFrequencyMode": "NTSC(60HZ)" ////“市电频率防闪模式”/“防频闪标准”, PAL(50HZ)\NTSC(60HZ)
}
```


#### 3.3 日夜参数

URL:/image/0/night-to-day

请求方法：PUT

请求示例：


```json
{
"iMode":0, // 转换模式, 0=自动转换, 1=定时转换, 2=保持不变
"iNightToDayFilterLevel": 5, // 切换阈值灵敏度,自动转换模式使用,0=高，1=中，2=低
"iNightToDayFilterTime": 5, // 切换滞后时间(s) 防抖,自动转换模式使用,1~60s
"iDawnTime":28800, // 晨曦时间(秒),定时转换模式使用,0~86400s
"iDuskTime":64800, // 黄昏时间(秒),需要大于iDawnTime时间，定时转换模式使用,0~86400s
"iProfileSelect": 0 // 配置文件选择, 保持不变模式使用, 0=通用, 1=白天, 2=夜晚
}
```


#### 3.4 图像基础调节

URL:/image/0/{scene_id}/adjustment

请求方法：PUT

请求示例：


```json
{
"iBrightness": 57, // 亮度 0-100 -> 内部 *2.55 到 0-255；过高泛灰
"iContrast": 50, // 对比度 0-100 -> *2.55；过高丢失中间层次
"iHue": 50, // 色调 0-100 -> *2.55；通常保持 50
"iSaturation": 50, // 饱和度 0-100 -> *2.55；高会鲜艳失真，低会发灰
"iSharpness": 50 // 锐度 0-100（直接传值）；高易出现振铃/噪点放大
}
```


#### 3.5 曝光参数

URL:/image/0/{scene_id}/exposure

请求方法：PUT

请求示例：


```json
{
"iExposureGain": 1, // 手动增益值 (整型，范围依 sensor 一般 1-128+)，自动模式下读取当前值
"sExposureMode": "auto", // 曝光模式：auto=自动；manual=手动；
"sExposureTime": "1/6", // 曝光时间 \"分子/分母\" 或小数秒；手动需<=帧周期 (1/FPS)
"sGainMode": "auto" // 增益模式：auto=自动；manual=手动，配合 iExposureGain
}
```


#### 3.6 背光参数

URL:/image/0/{scene_id}/blc

请求方法：PUT

请求示例：


```json
// 背光 / 高亮 / 暗区增强相关模块(sBLCRegion、sHDR、sHLC 三个同一时刻只能开启一个)
{
"sBLCRegion": "open", // 背光补偿区域开关：open=开启自动区域；close=关闭；
"iBLCStrength": 28, // 背光补偿强度 0-100，sBLCRegion 为open时使用
"sHDR": "close", // HDR 宽动态开关：open=开启；close=关闭；可能扩展 auto
"iHDRLevel": 1, // HDR宽动态强度等级（ISP3.5 未启用，固定为1），sHDR 为open时使用，
"sHLC": "close" // 高亮抑制开关：open=启用；close=关闭
"iHLCLevel": 1 // 高亮抑制(HLC)强度 1-100，sHLC 为open 时使用
}
```


#### 3.7 白平衡参数

URL:/image/0/{scene_id}/white-blance

请求方法：PUT

请求示例：


```json
{
"iWhiteBalanceCT": 2800, // color temperature value [2800, 7500]K
"sWhiteBlanceStyle":"manualWhiteBalance" // 模式：auto=自动； manual=手动可调色温；natural=自然光；streetlight=路灯，outdor=室外
}
```


#### 3.8 图像增强

URL:/image/0/{scene_id}/enhancement

请求方法：PUT

请求示例：


```json
{
"iSpatialDenoiseLevel": 50, // 空域降噪 0-100；若 noise_reduce_mode=close 或 3dnr 会被强制回 50
"iTemporalDenoiseLevel": 50, // 时域降噪 0-100；若 noise_reduce_mode=close 或 2dnr 会被强制回 50；过高拖影
"iNoiseReduceMode":  0 // 降噪模式：0 表示关闭, 为1 表示开启图像增强
}
```


## 录制设置


| URL | 已实现 | 已测试 | 备注 |
|---|---|---|---|
| /record/rule/config | **✓** | **✓** |  |
| /record/rule/schedule-rule-config | **✓** | **✓** |  |
| /record/rule/record-rule-config | **✓** | **✓** |  |
| /record/storage/config | **✓** | **✓** |  |
| /record/storage/status | **✓** | **✓** |  |
| /record/storage/control | **✓** | **✓** |  |
| /record/relay/<relay_uuid> | **✓** | **✓** |  |
| /record/relay/<relay_uuid>/<file_path> | **✓** | **✓** |  |

错误码定义，30000 为 Base，后加 Posix Error Code Table（省略业务中间层），实际只用到其中少量错误码，0 为正常。


### 触发录制规则


#### 1.1 录制类型配置

查询或配置录制模块触发的启用状态及默认的写入类型。

Path: /record/rule/config

查询示例：

请求类型：GET

响应示例：


```json
{
    "bRuleEnabled": true, // 布尔值，启用或禁用所有规则的评估，评估优先级：计划规则 > 录制规则
    "dWriterConfig": {
        "sFormat": "MP4", // 字符串，区分大小写，可选值之一："MP4", "JPG", "RAW"
        "iIntervalMs": 5000 // 整数，两次录制之间的延迟（以毫秒为单位），包含写入时间；0 表示不引入额外延迟的连续录制；默认为 5000ms
    }
}
```

配置示例：

请求类型：POST

请求示例：


```json
{
    "bRuleEnabled": true, // 布尔值，启用或禁用所有规则的评估，评估优先级：计划规则 > 录制规则
    "dWriterConfig": {
        "sFormat": "MP4", // 字符串，区分大小写，可选值之一："MP4", "JPG", "RAW"
        "iIntervalMs": 5000 // 整数，两次录制之间的延迟（以毫秒为单位），包含写入时间；0 表示不引入额外延迟的连续录制；默认为 5000ms
    }
}
```


#### 1.2 日程规则配置 

查询或配置日程计划规则配置。

Path: /record/rule/schedule-rule-config

查询示例：

请求类型：GET

响应示例：


```json
{
    "bEnabled": true, // 布尔值，启用或禁用计划规则，默认禁用（false），禁用时表示为任何时候
    "lActiveWeekdays": [ // 数组，活动录制时间段的时间范围，按本地时间评估，第一次初始化时默认为 Mon 00:00:00 Sun 24:00:00
        {
            "sStart": "Mon 00:00:00", // 字符串，格式："Day HH:MM:SS"，区分大小写的星期英文缩写和 ISO 8601 时间，（Day: Sun, Mon, Tue, Wed, Thu, Fri, Sat）
            "sEnd": "Sun 24:00:00" // 字符串，格式："Day HH:MM:SS"，小时 24:00:00 对表示一天结束是有效的
        }
        // ... 更多时间范围，例如整个星期：{"sStart": "Mon 00:00:00", "sEnd": "Sun 24:00:00"}，默认为该配置
    ]
}
```

配置示例：

请求类型：POST

请求示例：


```json
{
    "bEnabled": true, // 布尔值，启用或禁用计划规则，禁用时计划规则始终评估为 true
    "lActiveWeekdays": [ // 数组，活动录制时间段的时间范围，按本地时间评估，第一次初始化时默认为 Mon 00:00:00 Sun 24:00:00
        {
            "sStart": "Mon 09:00:00", // 字符串，格式："Day HH:MM:SS"，区分大小写的星期英文缩写和 ISO 8601 时间，（Day: Sun, Mon, Tue, Wed, Thu, Fri, Sat）
            "sEnd": "Mon 18:00:00" // 字符串，格式："Day HH:MM:SS"，小时 24:00:00 对表示一天结束是有效的
        }
        // ... 更多时间范围，例如整个星期：{"sStart": "Mon 00:00:00", "sEnd": "Sun 24:00:00"}
    ]
}
```


#### 1.3 录制规则配置 

查询或配置多个录制规则（触发器）的配置。

Path: /record/rule/record-rule-config

查询示例：

请求类型：GET

响应示例：


```json
{
    "sCurrentSelected": "INFERENCE_SET", // 录制条件，单选："INFERENCE_SET"，"TIMER"，"GPIO"，"TTY"，"HTTP"，"ALWAYS_ON", "SED"
    "lInferenceSet": [ // AI 推理规则集合，遵循 OR 规则，在录制期间的重复触发会被忽略，但仍会上报事件
        {
            "sID": "person_detection", // 字符串，名称（可不唯一，但建议唯一，事件上报时会包含该 ID）
            "iDebounceTimes": 3, // 整数，确认检测所需的连续帧数
            "lConfidenceFilter": [
                0.5,
                1.0
            ], // 浮点数组[min, max]，置信度阈值范围（数值范围 0.0-1.0）
            "lClassFilter": [
                "person",
                "car"
            ], // 字符串数组，目标类别名称（大小写敏感）
            "lRegionFilter": [ // Optional，目标区域，每个多边形遵循 OR 规则，最后合并为一整个，留空为不过滤
                {
                    "lPolygon": [ // 多边形数组，每个多边形是按顺时针或逆时针顺序排序的点列表（交互时建议能够移动已有的点或者已绘制的图形，边与边相交时，后端判定内外遵循图形学奇偶规则和左闭右开。为了避免前端交互复杂化和方便用户理解，建议前端在绘制多边形时避免边相交，对于有中空的复杂形状引导用户使用多个多边形，后端会自动处理）
                        [
                            0.0,
                            0.0
                        ],
                        [
                            0.5,
                            0.0
                        ],
                        [
                            0.5,
                            0.5
                        ],
                        [
                            0.0,
                            0.5
                        ], // ...浮点数组[x, y]，点列表 (数值范围0.0-1.0)
                    ]
                }
            ]
        },
        // ... 更多 AI 推理规则
    ],
    "dTimer": { // 定时触发规则，在录制期间的重复触发会被忽略，但仍会上报事件
        "iIntervalSeconds": 60 // 整数，触发间隔（秒）
    },
    "dGPIO": { // GPIO 触发规则，在录制期间的触发会被忽略，但仍会上报事件
        "sName": "GPIO3_B2", // 字符串, GPIO 引脚名称(也可以提供 iNum 字段，二选一)
        "sState": "FLOATING", // 字符串,单选："FLOATING", "PULL_UP", "PULL_DOWN"，目标引脚状态，可配置选项由 Info 接口中对应引脚的 Capabilities 确定
        "sSignal": "HIGH", // 字符串,单选："HIGH", "LOW", "RISING", "FALLING"，触发状态
        "iDebounceDurationMs": 100 // 整数,防抖时间 (>=0)
    },
    "dTTY": { // 串口触发规则，在录制期间的触发会被忽略，但仍会上报事件
        "sName": "UART4", // 字符串，系统配置中定义的 TTY 名称
        "sCommand": "RECORD" // 字符串，触发录制的命令字符串，长度上限由 Info 接口中对应 TTY 的 Buffer Size 决定
    },
    "dSED": { // 声音事件触发，在录制期间的触发会被忽略，但仍会上报事件
        "sID": "00000000-0000-0000-0000-000000000000", // 字符串，用于与推理时的 head_id 匹配的声学 head/模型 ID；空字符串表示接受任意模型
        "iConsecutiveWindowMs": 1000, // 整数，触发所需的连续活动持续时间（以毫秒为单位），必须 >= 0，单次触发须配置为 0
        "lConfidenceFilter": [0.5, 1.0], // 数字数组 [最小值, 最大值]，用于过滤的置信度范围，可配置范围在 0.0 到 1.0 之间
        "lClassFilter": ["doorbell", "baby_cry"] // 字符串数组，用于过滤的类别标签；空数组表示接受任意标签
    }
}
```

配置示例：

请求类型：POST

请求示例：


```json
{
    "sCurrentSelected": "INFERENCE_SET", // 录制条件，单选："INFERENCE_SET"，"TIMER"，"GPIO"，"TTY"，"HTTP"，"ALWAYS_ON"， "SED"
    "lInferenceSet": [ // AI 推理规则集合，遵循 OR 规则，在录制期间的重复触发会被忽略，但仍会上报事件
        {
            "sID": "person_detection", // 字符串，名称（可不唯一，但建议唯一，事件上报时会包含该 ID）
            "iDebounceTimes": 3, // 整数，确认检测所需的连续帧数
            "lConfidenceFilter": [
                0.5,
                1.0
            ], // 浮点数组[min, max]，置信度阈值范围（数值范围 0.0-1.0）
            "lClassFilter": [
                "person",
                "car"
            ], // 字符串数组，目标类别名称（大小写敏感）
            "lRegionFilter": [ // Optional，目标区域，每个多边形遵循 OR 规则，最后合并为一整个，留空为不过滤
                {
                    "lPolygon": [ // 多边形数组，每个多边形是按顺时针或逆时针顺序排序的点列表（交互时建议能够移动已有的点或者已绘制的图形，边与边相交时，后端判定内外遵循图形学奇偶规则和左闭右开。为了避免前端交互复杂化和方便用户理解，建议前端在绘制多边形时避免边相交，对于有中空的复杂形状引导用户使用多个多边形，后端会自动处理）
                        [
                            0.0,
                            0.0
                        ],
                        [
                            0.5,
                            0.0
                        ],
                        [
                            0.5,
                            0.5
                        ],
                        [
                            0.0,
                            0.5
                        ], // ...浮点数组[x, y]，点列表 (数值范围0.0-1.0)
                    ]
                }
            ]
        },
        // ... 更多 AI 推理规则
    ],
    "dTimer": { // 定时触发规则，在录制期间的重复触发会被忽略，但仍会上报事件
        "iIntervalSeconds": 60 // 整数，触发间隔（秒）
    },
    "dGPIO": { // GPIO 触发规则，在录制期间的触发会被忽略，但仍会上报事件
        "sName": "GPIO3_B2", // 字符串, GPIO 引脚名称(也可以提供 iNum 字段，二选一)
        "sState": "FLOATING", // 字符串,单选："FLOATING", "PULL_UP", "PULL_DOWN"，目标引脚状态，可配置选项由 Info 接口中对应引脚的 Capabilities 确定
        "sSignal": "HIGH", // 字符串,单选："HIGH", "LOW", "RISING", "FALLING"，触发状态
        "iDebounceDurationMs": 100 // 整数,防抖时间 (>=0)
    },
    "dTTY": { // 串口触发规则，在录制期间的触发会被忽略，但仍会上报事件
        "sName": "UART4", // 字符串，系统配置中定义的 TTY 名称
        "sCommand": "RECORD" // 字符串，触发录制的命令字符串，长度上限由 Info 接口中对应 TTY 的 Buffer Size 决定
    },
    "dSED": { // 声音事件触发，在录制期间的触发会被忽略，但仍会上报事件
        "sID": "00000000-0000-0000-0000-000000000000", // 字符串，用于过滤推理结果中的模型 ID，空字符串表示接受任意模型
        "iConsecutiveWindowMs": 1000, // 整数，触发所需的连续活动持续时间（以毫秒为单位），必须 >= 0，单次触发须配置为 0
        "lConfidenceFilter": [0.5, 1.0], // 数字数组 [最小值, 最大值]，用于过滤的置信度范围，可配置范围在 0.0 到 1.0 之间
        "lClassFilter": ["doorbell", "baby_cry"] // 字符串数组，用于过滤的类别标签；空数组表示接受任意标签
    }
}
```

**备注：**

11. 声音事件触发：
  1. 模型可视化、训练、切换控制台地址： `<https/http>://<hostname>``/extension/acousticslab`，配置项需显示并可点击跳转
  2. 当前模型信息获取地址：`<https/http>://<hostname>``/extension/acousticslab/api/v1/active`，GET 响应示例：

```json
{
  // ...
  "labels": [ // 用于提供 dSED.lClassFilter 中的可选择项
    "Cat",
    "_background_noise_"
  ],
  "runtime_head_id": "95115a6e-2f17-4ee9-ae9b-ec78b00e5c74", // 用于配置 dSED.sID，后端规则触发时会检查该 ID 是否与当前配置的模型一致，如果不一致默认忽略该检测结果
  // ...
}
```

  3. 类别标签格式化规则示例（仅用于为用户显示）：

```vbscript
function prettyCategoryName(name: string): string {
  if (name.length >= 2 && name.startsWith('_') && name.endsWith('_')) {
    const parts = name
      .slice(1, -1)
      .split(/[\s_-]+/)
      .filter((p) => p.length > 0);
    if (parts.length === 0) return name;
    return parts.map((p) => p.charAt(0).toUpperCase() + p.slice(1)).join(' ');
  }
  return name;
}
```

  4. 如果配置了 sID，考虑检查当前激活的模型和配置，如不匹配则显示标记提醒用户更新标签配置，默认建议隐藏并留空 sID 配置，检测逻辑优化为检查已配置的触发标签中是否包含当前激活的模型标签中不存在的类别

#### 1.4 录制规则模块状态信息

查询当前录制系统中规则模块的部分可配置项。

Path: /record/rule/info

查询示例：

请求类型：GET

响应示例：


```json
{
    "bReadyForNewEvent": true, // 布尔值，是否可以启动新的录制事件（如果当前事件仍在写入，则为 false）
    "dLastRuleEvent": { // 可选，仅在存在已完成的事件时存在，在当前事件完成时更新
        "sStatus": "COMPLETED", // 字符串，写入事件状态，可选值之一："PENDING", "WRITING", "COMPLETED", "FAILED", "INTERRUPTED", "CANCELED", "UNKNOWN"
        "iTimestamp": 1735574000 // 整数，毫秒级 Unix 时间戳
    },
    "dLastRuleEventOwner": { // 可选，当规则评估为 true 且当前事件完成时存在并更新
        "sRuleType": "TIMER", // 字符串，规则类型
        "sRuleID": "Hourly Timer", // 字符串，规则 ID
        "iTimestamp": 1735574400 // 整数，毫秒级 Unix 时间戳（应与其对应事件的时间戳相同）
    },
    "dAvailableGPIOs": { // 对象，可用的 GPIO 引脚
        "GPIO3_B2": { // 键：字符串，GPIO 引脚名称
            "iNum": 1, // 整数，GPIO 编号
            "sState": "FLOATING", // 字符串（可选），可选值之一："DISABLED", "FLOATING", "PULL_UP", "PULL_DOWN"，如果无法获取引脚状态则为 null
            "lCapabilities": ["FLOATING", "PULL_UP", "PULL_DOWN"], // 数组，包含所有可用的可配置输入模式，此处已列出所有可能的值，不用于外围电路配置
            "sLevel": "HIGH" // 字符串（可选），引脚的当前电平，可选值之一："HIGH", "LOW"，如果无法获取引脚电平则为 null
        }
        // ... 更多 GPIO 引脚
    },
    "dAvailableTTYs": { // 对象，可用的 TTY 设备
        "UART4": { // 键：字符串，TTY 名称
            "sSocketPath": "/dev/shm/versial0.sock", // 字符串，用于进程间通信的 Unix 套接字路径
            "iBufferSize": 1024 // 整数，缓冲区大小（字节），建议的最大命令长度
        }
        // ... 更多 TTY 设备
    },
    "bRecordEnabled": true, // 布尔值，目前媒体捕获是否已经启用
    "bMediaPaused": false, // 布尔值，目前媒体捕获是否已暂停（例如，由于底层编码器系统中的配置更新）
    "bVideoClipLengthSeconds": 60, // 整数，目标视频片段长度（秒）（估算值，由于 GOP 长度可变可能不准确）
    "dRecordSlot": { 
      // ... 参考储存状态 API 中的 Slot Schema，该项可能为 null，表示目标录制的储存分区插槽不存在
    }
}
```


#### 1.5 HTTP 规则触发

触发一次 HTTP 规则（需要提前配置 HTTP 规则）。

Path: /record/rule/http-rule-activate

请求类型：POST

**备注：**

12. 如果规则系统已禁用，返回错误码 30001 (EPERM)
13. 如果当前本地时间不在日程规则的时间内（仅限启用），返回错误码 30001 (EPERM)
14. 如果当前选定的规则不是 HTTP，返回错误码 30001 (EPERM)
15. 如果存储系统未就绪（无法写入），返回错误码 30016 (EBUSY)
16. 如果有正在处理中的事件，返回错误码 30016 (EBUSY)
17. 如果前一个录制事件仍在写入中，返回错误码 30016 (EBUSY)
18. 可通过“录制规则模块状态信息”接口查询到当前录制事件的状态，其中 ReadyForNewEvent 字段为真是 HTTP 规则触发成功的充要条件
19. 对于 HTTP 规则，建议前端交互时，提供可复制的请求链接，并根据链接展示一些请求用例（如使用 curl）

### 4.2. 存储 API 


#### 2.1 存储配置

查询或配置目标存储分区（插槽）配置。

Path: record/storage/config

查询示例：

请求类型：GET

响应示例：


```json
{
    "dSelectSlotToEnable": { // 对象，设置为 null 表示禁用当前启用的插槽或不启用任何插槽
        "sByDevPath": "/dev/sda1", // 字符串，用于过滤目标启用插槽的设备路径，空字符串表示跳过此过滤
        "sByUUID": "550e8400-e29b-41d4-a716-446655440000" // 字符串，用于过滤目标启用插槽的 UUID，空字符串表示跳过此过滤
    }
}
```

配置示例：

请求类型：POST

请求示例：


```json
{
    "dSelectSlotToEnable": { // 对象，设置为 null 表示禁用当前启用的插槽或不启用任何插槽
        "sByDevPath": "/dev/sda1", // 字符串，用于过滤目标启用插槽的设备路径，空字符串表示跳过此过滤
        "sByUUID": "550e8400-e29b-41d4-a716-446655440000" // 字符串，用于过滤目标启用插槽的 UUID，空字符串表示跳过此过滤
    }
}
```

**备注：**

20. ByDevPath, ByUUID 字段不允许同时为空；对于内置储存分区（“储存状态”接口中 Internal 字段为 True），下发配置时建议按 ByDevPath 过滤（更新系统分区在分区表的 UUID 可能变化）；对于外置储存分区，下发配置时建议按 UUID 进行过滤（也可以 Path + UUID，考虑到 UUID 碰撞概率低，不存在重复 UUID 情况下默认以 UUID 进行过滤即可）
21. 可配置为目前不存在的储存插槽，一旦满足过滤条件的储存插槽被插入，后端会完成自动初始化
22. GET 时可能获取到在“储存状态”中不存在的插槽，如：上次配置了 SD 卡，现在物理移除 SD 卡
23. 接口性质为异步的配置信息操作，返回成功的定义是当前配置格式合规并成功保存在磁盘，后台会有服务来尝试切换储存分区，因此：
  1. 实际设备是否被成功使能，由 储存状态 中的对应插槽的 Enabled 字段决定
  2. 一般切换不会超过 30 秒，实际则取决于设备的工作状态（正在录、存 RAW 图等，缓存落盘等，部分系统调用不可打断），未成功切换不会自动回退，前端应该轮询储存状态接口检查切换状态，如果超时应提示用户回退到之前选择的配置（正常情况下只要轮询结果成功了，设备一定会在几分钟内达到 READY 的状态）
  3. 无论轮询结果是什么，任何和设备状态相关的接口都应先检查对应储存插槽的状态是否满足调用该接口的最低状态条件，否则后端返回错误会影响用户体验，比如：
    1. RELAY 要求设备状态 >= CONFIGURED
    2. 删除文件或释放空间要求设备状态 >= CONFIGURED
    3. 未分区或分区不支持的两种状态，不影响配置目标使能设备，但是交互时应考虑，使能不会自动格式化设备，优先调用格式化接口并二次确认

#### 2.2 存储状态

查询所有存储插槽的当前状态。

Path: /record/storage/status

查询示例：

请求类型：GET

响应示例：


```json
{
    "lSlots": [
        {
            "sDevPath": "/dev/sda1", // 字符串，物理存储分区或卷的设备路径（一般不显示给用户）
            "sMountPath": "/mnt/sda1", // 字符串，目标挂载路径，始终非空，但如果 State < MOUNTED，则实际挂载点可能不存在
            "bRemovable": true, // 布尔值，存储设备是否可移除（指示是否可以将介质与读卡器/驱动器分离，可根据该项调整弹出按钮显示内容，如“弹出”或“取消挂载”）
            "bInternal": false, // 布尔值，存储设备是否为内部分区
            "sLabel": "MyDrive", // 字符串（如果不可用或尚未格式化则为 null），卷标，如果 State < NOT_MOUNTED 则该字段可能不存在
            "sUUID": "550e8400-e29b-41d4-a716-446655440000", // 字符串（如果不可用或尚未格式化则为 null），卷 UUID，如果 State < NOT_MOUNTED 则该字段可能不存在
            "sType": "ext4", // 字符串（如果不可用或尚未格式化则为 null），文件系统类型，如果 State < NOT_MOUNTED 则该字段可能不存在
            "bSelected": true, //布尔值，当前储存槽位是否已被选中启用，如果Selected== True，但 Enabled== False，按钮显示启用中动画
            "bEnabled": true, // 布尔值，当前储存槽位是否已被启用
            "bDirty": false, // 布尓值（Optional），是否脏盘（如脏盘建议提示用户将磁盘连接至计算机进行修复或者格式化，在未启用的情况下不自动挂载，未挂载情况下允许格式化，null 表示未检查或无法检查）
            "bSyncing": false, // 布尔值，当前的储存槽位是否在同步中（e.g. 通过其它方式删除大量文件后，在索引同步完成前，该项为 True）
            "bWriting": false, // 布尔值，当前插槽是否有活动的写入任务（例如，录制视频、写入图像）
            "bRotating": false, // 布尔值，当前插槽是否正在执行空间回收
            "eState": 8, // 整数，当前插槽的状态枚举值 (-1: ERROR, 1: NOT_FORMATTED_OR_FORMAT_UNSUPPORTED, 2: FORMATTING, 3: NOT_MOUNTED, 4: FILESYSTEM_CHECKING, 5: MOUNTED, 6: CONFIGURED, 7: INDEXING, 8: READY， 9: SATURATED)
            "sState": "READY", // 字符串，State 对应的状态字符串，可用于 i18n 映射("ERROR", "NOT_FORMATTED_OR_FORMAT_UNSUPPORTED", "FORMATTING", "FILESYSTEM_CHECKING", "NOT_MOUNTED", "MOUNTED", "CONFIGURED", "INDEXING", "READY"， "SATURATED")
            "iStatsSizeBytes": 1000000000, // 整数，分区的总大小（字节），如果 State < MOUNTED 则数据不准确
            "iStatsFreeBytes": 500000000, // 整数，分区的剩余空间（字节），如果 State < MOUNTED 则数据不准确
            "iQuotaMinimumRecommendBytes": 200000000, // 整数，建议的最小配额限制，如果设置的配额限制低于此值，可能会影响功能（如果磁盘分区总容量小于该值也应该予以警告，配额无限制时检查磁盘分区总容量）
            "iQuotaPreservedBytes": 0, // 整数，分区中为系统预留的空间，如果配额限制超过 (StatsSizeBytes - QuotaPreservedBytes)，超出部分可能无法完全使用（应予以用户提示，可考虑用滑动条）
            "iQuotaUsedBytes": 10000000, // 整数（optional），当前配额下的已用空间，如果 State < CONFIGURED 则为 null，如果 State < READY 则数据不准确
            "iQuotaLimitBytes": 100000000, // 整数，配置的配额限制，0 表示无限制，如果 State < CONFIGURED 则数据不准确或使用默认值
            "bQuotaRotate": true // 布尔值，是否启用循环覆盖，如果 State < CONFIGURED 则数据不准确或使用默认值
        },
        //...更多储存分区（槽位）
    ]
    "sDataDirPath"*:* "DCIM/100RECAM" // 字符串，在启用某个分区时提醒用户，该分区下的这个目录可能会被覆盖 or 删除，用于存储录制文件，（按 ISO 标准可为DCIM/XXXX，目前设备没明确的次级编号，可当成相对路径来处理， 如/mnt/sda1/DCIM/XXXX，提示时可以省略 MountPath)
}
```

**备注：**

24. 如果 Lable 不为空，磁盘辨识度优先显示 （Internal）-（Lable）-（Size 相关信息），如：外置储存 （XXXXX 的 XX 卡，32G）
25. 如果 Lable 为空，磁盘辨识度优先显示 （Internal）-（挂载路径）-（Size 相关信息），如：外置可移动磁盘（/mnt/xxx， 32G）
26. 存储状态是动态更新的；客户端应定期轮询以获取最新状态
27. 由于文件系统的开销，实际使用的配额空间 (QuotaUsedBytes) 可能略大于已录制文件大小的总和
28. QuotaPreservedBytes 字段是预留空间，用于确保系统稳定性并防止文件系统被完全写满，在接口中体现是为了保证知情
29. QuotaMinimumRecommendBytes 是一个参考值；将配额限制设置低于此值可能导致性能不佳或无法达到预期效果
30. 配额限制和循环覆盖设置仅在存储槽位处于 CONFIGURED（已配置）或更高状态时才会生效
31. 配额限制和循环覆盖设置是按储存槽位独立存储的，更改一个插槽的设置不会影响其他插槽，对于外置储存，以恰当的方式配置，移除后重新插入，储存系统会自动完成其初始化、索引、并根据规则开始写入
32. 并非所有的配额都能被完全使用。例如，如果存储设备上的剩余可用空间小于 QuotaLimitBytes - QuotaUsedBytes（即配额剩余量），那么实际可用空间将受限于设备物理剩余空间。此外，如果启用了循环覆盖，当可用空间耗尽时，系统将尝试通过删除最旧的文件来释放空间
33. 存储系统会根据需要自动处理存储插槽的挂载、卸载
34. 存储系统确保同一时间只有一个存储插槽处于启用状态，启用新的插槽将自动禁用之前启用的插槽
35. 直接修改已启用存储插槽的录像数据目录下的文件（尤其是大量修改）可能会干扰存储系统的正常运行（比如增加响应事件时的延迟，错过一个关键事件的记录），建议使用存储控制 API 进行文件删除操作
36. 存储系统在不同状态之间切换可能需要一些时间，客户端应监控 State 字段以准确告知用户存储插槽是否准备就绪可供使用
37. 使能的按钮可在储存状态 >=NotMounted 时显示
38. 目前由于 FANotify 在 Linux 内核 6.1 中对 exFAT 格式的分区支持存在问题，插入 exFAT 格式的 SD 卡默认提示为格式化或格式不支持，可通过点击格式化自动格式化为 vFAT(FAT32)
39. 目前由于内核和驱动相关 removable 标记位为 false，应用层对齐，对于 Slot 字段中 Removable 为 false 的分区插槽，不显示弹出按钮（显示的情况下后端返回错误影响用户体验），避免造成内核崩溃或其它问题
40. 状态 SATURATED（已饱和）表示该储存插槽的剩余配额（文件夹）或剩余空间（分区）不足，无法产生新的写入

#### 2.3 存储控制

对存储系统执行各种操作。

Path: /record/storage/control

配置示例：

请求类型：POST

请求示例：


```json
{
    "sTask": "ASYNC_STATUS", // 字符串（可选），控制操作任务类型，可选值之一："SYNC", "ASYNC_SUBMIT", "ASYNC_STATUS", "ASYNC_CANCEL"，默认为 "SYNC"
    "sAction": "FREE_UP", // 字符串，操作类型，可选值之一："FORMAT", "FREE_UP", "EJECT", "REMOVE_FILES_OR_DIRECTORIES", "CONFIG", "RELAY", "RELAY_STATUS", "UNRELAY"
    "sSlotDevPath": "/dev/sda1", // 字符串，目标插槽的设备路径，每个操作都需要
    "sTaskUID": "0-12345678901234567890", // 字符串（可选），是 ASYNC_STATUS / ASYNC_CANCEL 的可选过滤条件。当前行为：忽略非空值，空值强制不匹配
    "dSlotConfig": { // 对象（可选），仅对于同步 "CONFIG" 操作是必需的
        "iQuotaLimitBytes": 1073741824, // 整数，配额限制（以字节为单位），-1 表示无限制
        "bQuotaRotate": true // 布尔值，是否启用空间回收
    },
    "lFilesOrDirectoriesToRemove": [ // 字符串数组（可选），仅对于带有 SYNC 或 ASYNC_SUBMIT 的 "REMOVE_FILES_OR_DIRECTORIES" 操作是必需的
        "DCIM/20251016/event.mp4" // 字符串，文件或目录的相对路径
    ]
}
```

响应示例（阻塞请求模式）：


```json
{
    "dRelayStatus": { // 对象（Optional），仅在成功时的 "RELAY" 和 "RELAY_STATUS" 中存在
        "iRelayTimeoutRemain": 25, // 整数，中继超时剩余时间（秒）
        "iRelayTimeout": 300, // 整数，中继超时时间（秒）
        "sRelayDirectory": "..." // 字符串，中继目录名称
    }
}
```

**备注：**

41. RELAY 可被成功启用的条件之一应该是“储存状态”信息中对应的储存插槽  State 等级在 CONFIGURED 或其以上，交互时对于不满足条件的选项应该置灰（不可选），避免接口返回遗产影响用户体验
42. 异步 `sTask` (`ASYNC_*`) 仅受 `FORMAT`、`FREE_UP`、`EJECT` 和 `REMOVE_FILES_OR_DIRECTORIES` 支持。
43. `CONFIG`、`RELAY`、`RELAY_STATUS` 和 `UNRELAY` 是仅限同步的操作。
响应示例（异步请求模式）**：**

异步提交 (ASYNC_SUBMIT) 响应示例：


```json
{
    "sUID": "0-12345678901234567890", // 字符串，唯一的异步任务 ID
    "iCreatedTimestamp": 1776353445000, // 整数，任务创建的毫秒级 Unix 时间戳
    "iUpdatedTimestamp": 1776353445000, // 整数，上次任务更新的毫秒级 Unix 时间戳
    "sAction": "FREE_UP", // 字符串，提交期间传递的操作类型
    "sDevPath": "/dev/sda1", // 字符串，目标插槽的设备路径
    "sStatus": "QUEUED", // 字符串，任务状态，可选值之一："QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCEL_REQUESTED", "CANCELED"
    "bDone": false, // 布尔值，如果状态为已完成（SUCCEEDED, FAILED, CANCELED），则为 true
    "bCancelable": true, // 布尔值，如果任务仍然可以被取消，则为 true
    "iProgressPercent": 0, // 整数，预估完成进度 0-100
    "dResult": {} // 对象，最终或中间执行结果的详细信息
}
```

异步状态 (ASYNC_STATUS) 响应示例：


```json
{
    "lTasks": [ // 对象数组（成功匹配到的任务，如果不填 sTaskUID 可能有多个），如果没有匹配的任务则省略
        {
            "sUID": "0-12345678901234567890", // 字符串，唯一的异步任务 ID
            "iCreatedTimestamp": 1776353445000, // 整数，任务创建的毫秒级 Unix 时间戳
            "iUpdatedTimestamp": 1776353448000, // 整数，上次任务更新的毫秒级 Unix 时间戳
            "sAction": "FREE_UP", // 字符串，操作类型
            "sDevPath": "/dev/sda1", // 字符串，目标插槽的设备路径
            "sStatus": "RUNNING", // 字符串，当前的活动状态
            "bDone": false, // 布尔值，如果状态为已完成则为 true
            "bCancelable": true, // 布尔值，如果任务仍然可以被取消则为 true
            "iProgressPercent": 42, // 整数，预估完成进度 0-100
            "dResult": { // 对象，详细的操作结果（架构因 sAction 而异）
                "sFileOpsType": "FREE_UP", // 字符串（可选），对于文件操作为 "FREE_UP" 或 "REMOVE"
                "iRequestedCount": 10, // 整数（可选）
                "iProcessedCount": 4, // 整数（可选）
                "iSuccessCount": 4, // 整数（可选）
                "iFailedCount": 0, // 整数（可选）
                "iCode": 0, // 整数（可选），如果失败，则为非零系统错误代码
                "sMessage": "" // 字符串（可选），失败原因
            },
            "iQueuePosition": 0 // 整数（可选），0：正在运行，1..N：已排队，null：已完成（完成时的位置）
        }
    ]
}
```

异步取消 (ASYNC_CANCEL) 响应示例：


```json
{
    "lCancelledTasks": [ // 对象数组（成功匹配并取消的任务），如果没有匹配的任务则省略
        {
            "sUID": "0-12345678901234567890", // 字符串，唯一的异步任务 ID
            "iCreatedTimestamp": 1776353445000, // 整数，任务创建的毫秒级 Unix 时间戳
            "iUpdatedTimestamp": 1776353449000, // 整数，上次任务更新的毫秒级 Unix 时间戳
            "sAction": "FREE_UP", // 字符串，操作类型
            "sDevPath": "/dev/sda1", // 字符串，目标插槽的设备路径
            "sStatus": "CANCEL_REQUESTED", // 字符串，取消后当前更新的状态
            "bDone": false, // 布尔值，如果状态为已完成则为 true
            "bCancelable": false, // 布尔值，如果任务仍然可以被取消则为 true
            "iProgressPercent": 42, // 整数，预估完成进度 0-100
            "dResult": { // 对象，详细的操作结果（架构因 sAction 而异）
                "sFileOpsType": "FREE_UP", // 字符串（可选），对于文件操作为 "FREE_UP" 或 "REMOVE"
                "iRequestedCount": 10, // 整数（可选）
                "iProcessedCount": 4, // 整数（可选）
                "iSuccessCount": 4, // 整数（可选）
                "iFailedCount": 0 // 整数（可选）
            }
            // 注意：iQueuePosition 不在 ASYNC_CANCEL 响应中出现
        }
    ]
}
```

**备注：**

44. `FORMAT` 和 `EJECT` 仅在排队时可取消。
45. `FREE_UP` 和 `REMOVE_FILES_OR_DIRECTORIES` 在运行时也可取消（多个文件情况）。
46. 已接受的取消请求可能仍会报告 `sStatus: "CANCEL_REQUESTED"`；最终的 `CANCELED` 状态通过后续的 `ASYNC_STATUS` 请求可见。
47. 全局只有一个异步任务在运行。
48. 队列限制：6 个待处理任务。
49. 历史记录限制：每个 `{sAction, sSlotDevPath}` 保留 3 个已完成任务。
50. 如果没有匹配的条目，则省略 `lTasks` / `lCancelledTasks`，响应可能仅为 `{ "code": 0 }`。
51. 同步请求 `REMOVE_FILES_OR_DIRECTORIES` 仅返回成功删除的路径；不暴露失败路径的详细信息。
52. `EJECT` 或 `REMOVE_FILES_OR_DIRECTORIES`中只有一个对象或 `FREE_UP` 空目录时，进度百分比可能从 0-100 跳变。

### 4.3 文件 API

由于该部分功能由 Nginx 内部提供，错误码定义和返回字段的命名不符合目前其它组件的命名方式，客户端处理响应时应检查 HTTP Code。


#### 3.1 文件列表

通过中继机制获取文件内容。

Path: /storage/relay/<relay_uuid>（注意前缀不经过 CGI）

请求类型: GET

描述:

要访问文件，客户端必须首先通过存储操作 API (Storage Control) 请求 RELAY（中继）操作。这将创建一个由 UUID 标识的临时中继目录（符号链接），该 UUID 会在存储状态 API (Storage Status) 的 RelayStatus 中返回。客户端随后可以访问该目录下的文件。响应是标准的 Nginx Autoindex 格式。 

示例 1:

Path: /storage/relay/550e8400-e29b-41d4-a716-446655440000

请求响应 1：


```json
[
    {
        "name": "2025-10-16", // 字符串，文件名
        "type": "directory", // 字符串，文件类型，参考NginxAutoindex 模块类型官方文档（directory、file、other）
        "mtime": "Tue, 02 Dec 2025 03:31:20 GMT" // 字符串，文件最后修改时间
    },
    *...*
]
```

示例 2:

Path: /storage/relay/550e8400-e29b-41d4-a716-446655440000/2025-10-16

响应示例 2：


```json
[
    {
        "name": "2025-10-16 11-23-21 12345.mp4",
        "type": "file",
        "mtime": "Tue, 02 Dec 2025 03:31:20 GMT"
    },
    *...*
]
```

**备注：**

53. 中继目录是临时的，在一段时间不活动后会超时（默认 300 秒，在 RelayStatus 中会返回总超时时间和剩余时间）。
54. 重新请求 RELAY 服务会刷新超时时间。
55. 使用 UNRELAY 接口操作可显式关闭中继。

#### 3.2 文件获取

通过中继机制获取文件内容**。**

Path: /storage/relay/<relay_uuid>/<file_path>（注意前缀不经过 CGI）

请求类型: GET

可选请求头（用于视频缩略图）**：**Range: bytes=0-1023

请求示例:

Path: /storage/relay/550e8400-e29b-41d4-a716-446655440000/2025-10-16/2025-10-16 11-23-21 12345.mp4

**响应：**

包含 Content-Type: video/mp4 头（图片则是 Content-Type: image/jpeg）的二进制视频（图片）流，正常情况下响应代码 200 或 206（如果使用范围请求），更多细节参考 ngx_http_mp4_module 官方文档。

**备注：**

56. 对于视频，预先生成的缩略图遵循以下逻辑：/path/to/video.mp4 -> /path/to/.thumb/video.mp4.thumb.jpg，优先请求该缩略图能够大大缩减缩略图加载时间，缩略图也可能不存在，因此需要设计回落机制

### 4.4 HTTP 捕获

HTTP 捕获接口经由 CGI，在 IPC 实现，提供独立于规则录制系统的，手动捕获多种媒体类型的能力。


#### 4.1 状态查询

Path：`/record/capture/status`

请求类型：`GET`

响应示例：


```json
{
    "dLastCapture": { // Object (optional), current active capture if in progress, otherwise last completed capture, null if none
        "sID": "194e8b2c0000194e8b2c0001", // String, unique capture event ID
        "sOutputDirectory": "/mnt/sdcard/DCIM/20260114", // String, output directory path
        "sFormat": "MP4", // String, capture format ("MP4", "JPG", "RAW")
        "iVideoLengthSeconds": 60, // Integer, optional, present only for video captures with finite length
        "sStatus": "WRITING", // String, write event status ("PENDING", "WRITING", "COMPLETED", "FAILED", "INTERRUPTED", "CANCELED", "UNKNOWN")
        "iTimestamp": 1736870400000, // Integer, Unix timestamp in milliseconds
        "sFileName": "Capture 20260114 143000 123456.mp4" // String, generated file name
    },
    "bReadyToStartNew": true, // Boolean, whether a new capture can be started (false if active capture in progress)
    "bStopRequested": false // Boolean, whether a stop capture request is pending
}
```


#### 4.2 开始捕获

Path：`/record/capture/start`

请求类型：`POST`       

请求示例：


```json
{
    "sOutput": "/mnt/sdcard/DCIM/20260114", // String, absolute path under storage mount point (directory or full file path)
    "sFormat": "MP4", // String, capture format: "MP4" (video), "JPG" (image), "RAW" (image)
    "iVideoLengthSeconds": 60 // Integer, optional, video clip length in seconds; omit for continuous recording
}
```

响应示例：


```json
{
    "dCapture": { 
        "sID": "194e8b2c0000194e8b2c0001", // String, unique capture event ID
        "sOutputDirectory": "/mnt/sdcard/DCIM/20260114", // String, output directory path
        "sFormat": "MP4", // String, capture format
        "iVideoLengthSeconds": 60, // Integer, optional, present only for video captures with finite length
        "sStatus": "PENDING", // String, initial write event status
        "iTimestamp": 1736870400000, // Integer, Unix timestamp in milliseconds
        "sFileName": "Capture 20260114 143000 123456.mp4" // String, generated file name
    }
}
```

**备注：**

57. Output：
  1. 不为空，且为绝对路径，只能以 `/mnt` 起始，并且非常不建议将捕获文件储存在录制目录下
  2. 如果为文件夹，则会根据捕获类型自动命名捕获文件，命名格式为 `Capture YYYY-MM-DD HH.MM.SS XXXX.XXX`，文件夹不存在会自动创建，文件存在会自动覆盖
  3. 如果为该路径为 `.xxx`，如 `.mp4` 结尾，如果其和当前的捕获类型一致，则会判定文件，会自动创建其父目录（如果不存在），如果文件存在则会自动覆盖，否则将该路径视为文件夹
58. `iVideoLengthSeconds` 可选，如果不设置则需要手动停止录制，任意正值，则在录制时长达到该长度后自动停止（需要注意等待 GOP 中 I 帧的时间也计算在内），过短的录制时长可能导致视频空白
59. 该接口为异步接口，请求返回后仅表示创建捕获事件成功，`sStatus` 用于追踪该捕获的状态，需配合状态查询接口跟踪录制状态



#### 4.3 停止捕获

Path: `/record/capture/stop`

请求类型：`POST`

**备注：**

60. 该接口为异步接口，请求返回后仅表示请求停止当前活动的捕获事件成功，需配合状态查询接口跟踪录制状态
61. 仅当当前状态中 `dActiveCapture` 不为 `null` 且不存在未执行的停止请求时，停止捕获返回成功
62. 仅对视频类型（MP4）有效，对于设定了 `iVideoLengthSeconds` 的捕获，也可以提前结束

## AI推理


| **URL** | **已实现** | **已测试** | **备注** |
|---|---|---|---|
| /model/list | **✓** | **✓** |  |
| /model/upload | **✓** | **✓** |  |
| /model/delete | **✓** | **✓** |  |
| /model/info | **✓** | **✓** |  |
| /model/algorithm | **✓** | **✓** |  |
| /model/inference | **✓** | **✓** |  |
| /ws/inference/results | **✓** | **✓** |  |
| /notify/cfg | **✓** | **✓** |  |
| /model/get_model |  |  | 请求sensecraft平台模型 |

模型文件列表如下:

/userdata/config/model/rknn/model1.rknn

/userdata/config/model/rknn/model1.json

/userdata/config/model/rknn/model2.rknn

/userdata/config/model/rknn/model2.json

/userdata/config/model/rkllm/model1.rkllm

/userdata/config/model/rkllm/model1.json


### 模型管理


#### 1.1 获取模型列表

功能：获取设备已有模型列表

URL：/model/list

请求方法：GET

响应示例：


```json
[
{
"model":"yolov5.rknn"    // 模型文件名
"modelInfo":{
"name": "yolov5",    // 模型名, 模型信息文件为<name>.json
"framework": "rknn", //模型类别 rknn/rkllm , 模型文件为<name>.<framework>
"version": "1.0.0",  //版本号
"category": "Object Detection", //模型类型
"algorithm": "YOLOV5",  // 模型算法
"description": "xxx",   // 模型描述
"classes": [            // 类别
"person",
"xxx"
],
"metrics": {     //评估指标, 不同模型类型，里面的字段不一样
"iou": 60,
"confidence": 60,
"topk":100
},
"author": "Seeed Studio",  //作者
"size": 1110, // 模型大小
"md5sum": "b3312af49a5d59a2533c973695a2267a" // 模型文件md5校验
}
},
{
"model":"yolov8.rknn"
"modelInfo":{}  // 没有找到模型信息为空
}
]
```


#### 1.2 上传模型

分段上传，支持断点续传

功能：开始上传

URL：/model/upload

请求方法：POST

Content-Type: text/plain

content-length:0

参数: upload-type=resumable

响应：

头部信息有: File-Id:123  //创建文件的唯一ID

功能：上传模型

URL：/model/upload

请求方法：POST

Content-Type: text/plain

content-length=524288

content-range：bytes 524288-1048575

参数: id=123

内容: 模型二进制内容

功能：结束上传

URL：/model/upload

请求方法：POST

Content-Type: text/plain

参数: 

start=123

File-name=yolov5.rknn

md5sum=b3312af49a5d59a2533c973695a2267a


[图片: OsmYbzOVJoXN11x6UWQclc9unMe]




#### 1.2 删除模型

功能：删除模型

URL：/model/delete

请求方法：DELETE

参数: File-name=yolov5.rknn // 模型名


#### 1.3 获取模型信息

功能：获取模型信息

URL：/model/info

请求方法：GET

参数: File-name=yolov5.rknn // 模型名

响应示例：


```json
{
        "name": "yolov5", // 模型名, 模型信息文件为<name>.json
        "framework": "rknn", //模型rknn/rkllm , 模型文件为<name>.<framework>
        "version": "1.0.0", //版本号
        "category": "Object Detection", //模型类型
        "algorithm": "YOLOV5", // 模型算法
        "description": "xxx", // 描述
        "classes": [ // 类别
                "person",
                "xxx"
        ],
        "metrics": { //评估指标
                "iou": 0.6,
                "confidence": 0.6,
                "topk": 100
        },
        "author": "Seeed Studio", //作者
        "size": 1110, // 模型大小
        "md5sum": "b3312af49a5d59a2533c973695a2267a" // 模型文件md5校验
}
```


#### 1.4 模型信息配置

功能：设置或添加模型信息

 URL:/model/info

请求方法：POST

参数: File-name=yolov5.rknn // 模型名

请求示例：


```json
{
        "name": "yolov5", // 模型名, 模型信息文件为<name>.json
        "framework": "rknn", //模型rknn/rkllm , 模型文件为<name>.<framework>
        "version": "1.0.0", //版本号
        "category": "detection", //模型类型 detection、classification、segmentation、tracking、keypoints、obb
        "algorithm": "YOLOV5", // 模型算法
        "description": "xxx", // 描述
        "classes": [ // 类别
                "person",
                "xxx"
        ],
        "metrics": { //评估指标
                "iou": 0.6,
                "confidence": 0.6,
                "max_obj": 100
        },
        "author": "Seeed Studio", //作者
        "size": 1110, // 模型大小
        "md5sum": "b3312af49a5d59a2533c973695a2267a" // 模型文件md5校验
}
```

注意: 一定是先上传模型文件， 在配置模型信息

metrics 字段说明， 不能模型类型， 所包含的字段不一样

detection、segmentation 类型模型


```text

"metrics": { 
    "iou": 0.6,  // 浮点数 0~1
    "confidence": 0.6, // 浮点数 0~1
    "max_obj": 100   // 整数
}
```

classification 类型模型


```text

"metrics": { 
    "confidence": 0.6, //浮点数 0~1
    "topk": 100   // 整数
}
```

tracking 类型模型


```text

"metrics": {
    "iou": 0.6,  // 浮点数 0~1 
    "confidence": 0.6, //浮点数 0~1
    "high_thresh": 0.6, //浮点数 0~1
    "low_thresh": 0.6, //浮点数 0~1
    "match_thresh": 0.6, //浮点数 0~1
    "track_buffer": 1,  // 整数
    "max_obj": 100   // 整数
}
```

keypoints 类型


```text

"metrics": { 
    "confidence": 0.6, // 浮点数 0~1
    "max_obj": 100   // 整数
}
```

obb  类型


```text

"metrics": { 
    "iou": 0.6,  // 浮点数 0~1
    "confidence": 0.6, // 浮点数 0~1
    "angle_range": "12", //字符 
    "max_obj": 100   // 整数
}
```


| 类型 | 字段 | 校验规则 |
|---|---|---|
| detection / segmentation | `iou`, `confidence` | 数值，0~100（支持比例或百分比） |
|  | `max_obj` | 非负整数 |
| classification | `confidence` | 数值，0~100 |
|  | `topk` | 非负整数 |
| tracking | `iou`, `confidence`, `high_thresh`, `low_thresh`, `match_thresh` | 数值，0~100 |
|  | `track_buffer`, `max_obj` | 非负整数 |
| keypoints | `confidence` | 数值，0~100 |
|  | `max_obj` | 非负整数 |
| obb | `iou`, `confidence` | 数值，0~100 |
|  | `angle_range` | 字符串 |
|  | `max_obj` | 非负整数 |

所有 metrics 字段均为**可选**（与 `rc_model_parse_info` 一致），有则校验类型和范围，无则忽略。浮点范围上限用 100 而非 1，是因为 `rc_model_metrics_get_percent` 会自动把 >1 的值除以 100 归一化。

已进行更改。


#### 1.4 模型算法支持

功能：获取当前支持的模型算法

 URL:/model/algorithm

请求方法：GET


```json
{
"lDetection":[
yolov5,
yolov8
]
"lClassification":[
yolov5,
yolov8
]
"lSegmentation":[]
"lTracking":[]
"lKeypoint":[]
}
```


### 推理


#### 2.1 获取当前推理状态

功能: 获取推理状态

URL:/model/inference

请求方式：GET

参数: id=0

响应示例：


```json
{
    "iEnable": 1, //使用推理, 0 为关闭推理, 1 使能推理
    "sStatus": "running"  // 推理的状态starting/running/stopping/stopped/error
    "sModel": "yolov5.rknn"; //当前运行的模型
    "iFPS": 30; //推理频率
    "iActualFPS":10 // 当前推理频率
}

```


#### 2.2 推理配置

功能: 获取推理状态

URL:/model/inference

请求方式：POST

参数: id=0

响应示例：


```json
{
    "iEnable": 1, //使用推理, 0 为关闭推理, 1 使能推理
    "sModel": "yolov5.rknn"; //当前运行的模型
    "iFPS": 30; //推理频率
}
 
```

注意: 

- 如果这个模型没有对应的模型信息，则不能使能
- 修改之后自动会重启模型推理

#### 2.3 推理重启

功能: 重启推理，一般是修改模型信息之后

URL:/model/inference-restart

请求方式：POST

参数: id=0

响应示例：


```json
{
"code": 0,                // 成功返回0，错误返回其他错误码
"message":"可携带相关错误信息",        //
}
```


### 推理输出


#### 3.1 推理结果输出

功能：获取触发记录

URL：/ws/inference/results

请求方式：websocket

响应示例：

"2024-01-15 14:30:25: 检测到 person 置信度 0.85 位置 (120,80,250,300)"


#### 3.1 推理结果输出配置

功能：获取推理输出配置

URL：/notify/cfg

请求方式：GET

响应示例：


```json
{
"iMode":1,//输出方式,0: 关闭, 1: mqtt, 2: http, 3: uart
"dTemplate": {//输出模板
"sDetection":"{timestamp}: 检测到 {class} 置信度 {confidence} 位置 ({x1},{y1},{x2},{y2})",
"sClassification":"",
"sSegmentation":"",
"sTracking":"",
"sKeypoint":"",
"sOBB":""
},
"dMqtt":{//MQTT 配置
"sURL": "mqtt.example.com",//broker 地址
"iPort": 1883,//端口
"sTopic": "results/data",//topic
"sUsername": "name",//用户名
"sPassword": "root",//密码
"sClientId": "test"   // 客户端ID
},
"dUart": {//串口配置
"sPort": "/dev/ttyS0"//串口号
},
//http
"dHttp":{
"sUrl": "http://192.168.1.111/results/data",//htpp api 接口
"sToken": "admin xxx"//token 鉴权
}
}
```

功能：推理输出配置

URL：/notify/cfg

请求方式：POST

响应示例：


```json
{
        "iModel": 1, //输出方式, 0: 关闭, 1: mqtt, 2: http, 3: uart
        "dTemplate": { //输出模板
                "sDetection": "{timestamp}: 检测到 {class} 置信度 {confidence} 位置 ({x1},{y1},{x2},{y2})",
                "sClassification": "",
                "sSegmentation": "",
                "sTracking": "",
                "sKeypoint": "",
                "sOBB": ""
        },
        "dMqtt": { //MQTT 配置
                "sURL": "mqtt.example.com", //broker 地址
                "iPort": 1883, //端口
                "sTopic": "results/data", //topic
                "sUsername": "name", // 用户名
                "sPassword": "adfasf" //密码
                "sClientId": "test" // 客户端ID
        }
        "dUart": { //串口配置
                "sPort": "/dev/ttyS0" // 串口号
        }
        //http
        "dHttp": {
                "sUrl": "http://192.168.1.111/results/data", //htpp api 接口
                "sToken": "admin xxx" //token 鉴权
        }
}
```

功能：推理输出配置

URL：/notify/staus

请求方式：GET

响应示例：


```json
{
        "dMqtt": {
                "status": "disable",
                "msg": ""
        },
        "dHttp": {
                "status": "disable",
                "msg": ""
        },
        "dUart": {
                "status": "ok",
                "msg": ""
        }
}
```


## 终端和日志


| **URL** | **以实现** | **已测试** | **备注** |
|---|---|---|---|
| /ws/system/terminal | **✓** | **✓** |  |
| /ws/system/logs | **✓** | **✓** |  |


#### 终端

功能：终端交互

URL:/ws/system/terminal

请求方式：websocket

备注：后端使用ttyd，前端使用Xterm.js


#### 日志

功能：系统日志

URL：/ws/system/logs

请求方式：websocket

响应示例：


```json
//初次建立连接发送的格式
[
{
"sTimestamp":"13212146584",
"sLevel":"INFO",
"sData":"系统启动"
}
...
]
```


```json
//后续增量发送
{
"sTimestamp":"13212146584",
"sLevel":"INFO",
"sData":"系统启动"
}
```


## 六、SenseCraft AI 服务 API（reCamera · RKNN）

**测试环境 Base URL（已上线） https://test-sensecraft-train-api.seeed.cc**

**正式环境 Base URL（未上线） https://sensecraft-train-api.seeed.cc**


### 6.1 登录授权流程

- reCamera RV1126B的前端鉴权流程涉及前端通过Sensecraft授权获取token，后端通过HTTP请求解析token获取user_id。

#### 1. 设备前端 鉴权获取Token

- 前端通过重定向到Sensecraft授权页面获取token，URL格式为：**https://sensecraft.seeed.cc/ai/authorize?client_id=seeed_recamera&response_type=token&scop=profile&redirec_url=**http%3A%2F%2F129.0.0（需替换redirec_url为本地地址）。
- 授权成功后，回调返回**token**，前端需接收并保存该token。

#### 2. 设备后端 解析Token获取User_ID

- 后端需调用Sensecraft API解析token，使用**POST**请求到端点：**https://sensecraft-hmi-api.seeed.cc/api/v1/user/login_token**。
- 请求头需包含**Authorization**字段，值为**获取的token**。
- 解析响应后可获取user_id，用于后续训练服务接口调用。

#### 3. 流程注意事项

- 前端直接调用解析API可能触发跨域问题，建议由***后端处理获取USER_ID的HTTP请求***。
- token为Sensecraft AI的授权token，另一个refresh_token是用于在token过期后 获取新的token使用
  - token过期，使用refresh_token获取新的token
  - refresh_token过期，就要求重新登陆
- 下面的模型转换接口***暂时不需要使用token***，只需要user_id即可使用，所以目前解算一次即可【2025年12月17日】

### 6.2 创建模型转换任务（ONNX → RKNN）


#### 6.2.1 **POST** **/v1/api/create_task**

**说明**

- 用于将 **ONNX 模型转换为 RKNN**
- 本接口面向 **reCamera（RV1126B）设备**
- 以下参数在本业务场景中为 **固定值，但必须由前端显式传入**，后端不会自动补全
**Request（multipart/form-data）**

**必需参数**


| **参数名** | **类型** | **说明** |
|---|---|---|
| user_id | string | 通过 6.1 登录流程获取 |
| framework_type | int | 固定值：9（RKNN） |
| device_type | int | 固定值：40（reCamera） |
| file | binary | 待转换的模型文件，**后缀必须为 .onnx** |

**可选参数（量化 / Calibration）**


| **参数名** | **类型** | **说明** |
|---|---|---|
| dataset_file | binary | **用于量化的图片数据集（zip 格式）** |
| prompt | string | 对转换无影响，可以用于**保存原始文件的名称，便于设备端区分** |

**dataset_file 说明**

- 内容为：**一组图片文件的 zip 压缩包**
- 后端会自动：
  - 解压 zip
  - 将图片整理为内部量化数据集
  - 用于模型 calibration / quantization
- 行为规则：
  - ✅ 传入 dataset_file → 执行量化并导出量化后的 RKNN
  - ❌ 不传 dataset_file → 使用 **默认数据集（100张 coco数据集）** 进行量化
**Response（示意）**


```json
{
"code": 0,
"msg": "ok",
"data": {
"model_id": "54305aef-26cd-42f0-a5f8-cfd3c16bb798", // 任务 / 模型的唯一标识
"created_at": "",
"model_size": null
}
}
```

- **建议前端需保存该 model_id，用于后续状态查询与模型下载**

### 6.3 获取用户的模型列表


#### 6.3.1 **GET**** /v1/api/get_training_records**

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| user_id | string | 必填 |
| framework_type | int | 固定值：9（RKNN） |
| device_type | int | 固定值：40（reCamera） |
| page | int | 页码 |
| size | int | 每页数量 |

**Response（示例）**


```json
{
"code": 0,
"msg": "",
"data": {
"total": 1,
"records": [
{
"user_id": "leo",
"model_id": "54305aef-26cd-42f0-a5f8-cfd3c16bb798",
"prompt": "string",
"progress": 100,
"framework_type": 9,
"device_type": 40,
"error_message": null,
"status": "done",
"started_at": "1765940051883",
"finished_at": "1765940109736",
"created_at": "1765940109692",
"model_size": "7776313"
}
],
"undone": []
}
}
```

**关键字段说明**


| **字段** | **说明** |
|---|---|
| model_id | 模型唯一 ID |
| status | 任务状态 |
| progress | 当前进度（0~100） |
| error_message | 错误信息（失败时非空） |
| model_size | 模型大小（字节，字符串） |
| 时间字段 | Unix 毫秒时间戳 |


### 6.4 获取转换任务当前状态


#### 6.4.1 **GET** **/v1/api/train_status**

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| user_id | string | 必填 |
| model_id | string | 必填 |

**Response（示例）**


```json
{
"code": 0,
"msg": "",
"data": {
"status": "done",
"error_message": null,
"modelId": "54305aef-26cd-42f0-a5f8-cfd3c16bb798",
"prompt": "string",
"framework_type": 9,
"started_at": "1765940051883",
"finished_at": "1765940109736"
}
}
```

**状态说明（当前约定）**


| **status** | **含义** |
|---|---|
| init | 任务初始化 |
| 数值 | 任务进行中 |
| done | 转换完成 |
| error | 转换失败 |

**前端轮询约定（建议）**

- 在调用 create_task 成功后：
  - 前端 **定期轮询** /train_status
- 推荐策略：
  - 轮询间隔：**2 秒**
  - 根据返回的 status / progress 更新 UI
- 仅当：
  - status === "done"
前端才可以调用 /get_model 下载模型


### 6.5 获取转换完成的模型


#### 6.5.1 **GET**** /v1/api/get_model**

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| user_id | string | 必填 |
| model_id | string | 必填 |

**Response**

#Response headers

x-model-md5: cf333e039fe2fa26526b50265af00cc2

- 返回 **.rknn 模型文件**
- 以 **二进制文件流** 形式返回
- 前端 / 设备端应直接保存为：{model_id}.rknn

#### 6.5.2 **GET**** /v2/api/get_model**

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| user_id | string | 必填 |
| model_id | string | 必填 |

**Response**


```json
{
"code": 0,
"msg": "ok",
"data": {
"model_id": "54db1610-cde7-4984-b39d-802f13dd829c",
"task_id": 779,
"display_name": "reCamera_20251226064309.rknn(ONNX -> RKNN)",
"display_ext": "rknn",
"framework_type": 9,
"device_type": 40,
"status": "done",
"download_url": "http://test-sensecraft-train-api.seeed.cc/v1/api/get_model?model_id=54db1610-cde7-4984-b39d-802f13dd829c&task_id=779&user_id=436023573310544",
"download_filename": "54db1610-cde7-4984-b39d-802f13dd829c.rknn",
"md5": "cf333e039fe2fa26526b50265af00cc2",
"model_size": "4361420",
"classes": null,
"metadata": {
"md5": "cf333e039fe2fa26526b50265af00cc2",
"model_size": "4361420"
}
}
}
```

- download_url用于下载 **.rknn 模型文件，**以 **二进制文件流** 形式返回*【本质就是v1的get_model】*
- md5字段可用于**校验模型完整一致性**
- 前端 / 设备端应直接保存为：{model_id}.rknn

### 6.6 删除模型


#### 6.5.1 **GET**** /v1/api/del_model**

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| user_id | string | 必填 |
| model_id | string | 必填 |

**Response（示例）**


```json
{
"code": 0,
"msg": "del ok",
"data": {
"model_id": "15daf0f8-7e27-4d94-9f4a-7cc8871be824"
}
}
```


### 6.7 完整交互流程说明（前端参考）

┌─────────────┐

│  前端界面  │

└──────┬──────┘

       │

       │ 1. 用户填写表单，选择任务类型

       │

       ▼

┌─────────────────────┐

│ POST /create_task   │

└──────┬──────────────┘

       │

       │ 2. 返回 model_id

       │

       ▼

┌────────────────────┐

│ 保存 model_id       │

│ 显示“任务创建成功”│

└──────┬─────────────┘

       │

       │ 3. 开始轮询

       │

       ▼

┌─────────────────────┐

│ GET /train_status   │

│ (每 2 秒轮询一次)  │

└──────┬──────────────┘

       │

       ├─ status = init / 数值

       │    → 更新进度条，继续轮询

       │

       ├─ status = done

       │    → 显示完成，提供下载按钮

       │

       └─ status = error

       │    → 显示 error_message

       │

       ▼

┌─────────────────────┐

│ GET /get_model   │

│ 下载 .rknn 文件    │

└─────────────────────┘




## GPIO

请参考 reCamerav2软件概要设计中 HTTP APIs 章节，因前端并不直接使用这些接口，暂时放在软件概要设计中。


## 基础文件 API


### 8.1 获取/删除文件


#### 8.1.1 GET - /api/v1/file

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| path | string | 必填，以 /mnt 开头的绝对路径（安全限制） |

**Headers**


| **参数** | **说明** |
|---|---|
| Range: bytes=start-end | 可选，HTTP Range 请求 |

常见响应头：

- Content-Type：根据扩展名推断

      - .jpg/.jpeg -> image/jpeg

      - .png -> image/png

      - .gif -> image/gif

      - .mp4 -> video/mp4

      - .json -> application/json

      - .txt -> text/plain

      - 其他 -> application/octet-stream

- Accept-Ranges: bytes

- Content-Length：返回 payload 大小

- Content-Range：在 206 响应中出现

错误响应为空响应体，详细信息放在 X-Error 响应头中。


#### 8.1.2 DELETE - /api/v1/file

**Query Parameters**


| **参数** | **类型** | **说明** |
|---|---|---|
| path | string | 必填，以 /mnt 开头的绝对路径（安全限制） |

返回 HTTP Code 204 or 200，错误响应为空响应体，详细信息放在 X-Error 响应头中。


## 应用平台 API

本章说明当前固件 main 分支新增的应用管理、结果流和设备扩展能力接口。每个接口均独立列出 URL、请求方法、请求/响应格式及示例；示例使用占位设备地址和测试数据。


### 9.1 通用调用约定

**服务地址：**HTTPS 接口以 https://<device-host> 为基准；App Center 根路径为 /api/app-center/v1。
**身份认证：**公网/浏览器请求使用登录后获得的 Cookie: token=<JWT>。Bearer 头不能替代 nginx/entry.cgi 的登录校验。
**同源保护：**POST、PUT、DELETE 需携带与设备地址完全一致的 Origin；跨域 Origin 返回 403。接口不提供 CORS/OPTIONS 调用模式。
**通用 JSON：**除上传、SSE、WebSocket 和图标资源外，请求/响应为 application/json；JSON 请求体必须为对象，最大 1 MiB。

**异步操作：**安装确认、启动、停止、重启和卸载返回 202 及 operation；202 只表示已受理，应轮询 GET /operations 直到 succeeded 或 failed。
**通用错误：**应用中心错误通常为 {"error":"错误说明"}。边界常见 401/403，参数错误 400，不存在 404，资源忙 409，服务不可用 503，暂存空间不足 507。


```json
{
  "error": "错误说明"
}
```


### 9.2 上传策略与发布者信任


#### GET /api/app-center/v1/policy

**URL：**/api/app-center/v1/policy
**请求方法：**GET
**功能说明：**读取设备当前生效的 manifest、上传配额、签名与 Owner 公钥策略。

**请求格式：**无请求体；可发送 Accept: application/json。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**manifest.required_version；upload 中的文件名、大小、解包和暂存限制；signature 中的签名、同源未签名包和 Owner 公钥策略。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "manifest": {
    "required_version": 2
  },
  "upload": {
    "package_field": "package",
    "signature_field": "signature",
    "filename_pattern": "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\\.tar\\.gz$",
    "max_package_bytes": 209715200,
    "max_request_bytes": 209977344,
    "max_signature_bytes": 16384,
    "max_unpacked_bytes": 419430400,
    "max_members": 4096,
    "max_staging_bytes": 536870912,
    "max_staged_uploads": 8,
    "min_free_bytes": 134217728,
    "ttl_sec": 86400
  },
  "signature": {
    "algorithm": "ecdsa-sha256",
    "encoding": "base64-der",
    "required": true,
    "invalid_signatures_rejected": true,
    "local_web_unsigned": {
      "allowed": true,
      "source": "local-web",
      "channel": "app-center-v1-same-origin",
      "requires_explicit_confirmation": true,
      "confirmation_field": "unsigned_risk_confirmed",
      "auto_start": false,
      "warning_code": "unsigned-root-code"
    },
    "owner_keys": {
      "management_enabled": true,
      "format": "pem",
      "curve": "P-256",
      "max_keys": 16,
      "max_key_bytes": 65536,
      "explicit_confirmation_required": true
    }
  }
}
```

**关键状态码：**200 成功；401 未登录；403 Origin/访问边界拒绝；500 服务异常。
**注意事项：**限制可由设备配置覆盖，客户端必须读取实时响应，不应硬编码示例值。当前策略没有单独的 icon 特性开关。


#### GET /api/app-center/v1/trust

**URL：**/api/app-center/v1/trust
**请求方法：**GET
**功能说明：**列出 Vendor 与 Owner 发布者公钥的公开元数据和设备限制，不返回 PEM 内容。

**请求格式：**无请求体。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**keys[].kind/name/label/fingerprint/algorithm/removable；limits.max_owner_keys/max_trust_key_bytes。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "keys": [
    {
      "kind": "vendor",
      "name": "release_pub.pem",
      "fingerprint": "sha256:<64hex>",
      "algorithm": "ecdsa-sha256",
      "removable": false
    },
    {
      "kind": "owner",
      "label": "Factory CI",
      "fingerprint": "sha256:<64hex>",
      "algorithm": "ecdsa-sha256",
      "removable": true
    }
  ],
  "limits": {
    "max_owner_keys": 16,
    "max_trust_key_bytes": 65536
  }
}
```

**关键状态码：**200 成功；401/403 访问边界拒绝；500 信任存储读取失败。
**注意事项：**fingerprint 是规范化 SPKI 的 SHA-256 指纹；公钥私钥和 PEM 正文不会从该接口导出。


#### POST /api/app-center/v1/trust/owners

**URL：**/api/app-center/v1/trust/owners
**请求方法：**POST
**功能说明：**经设备所有者显式确认后导入一个 P-256 PEM 公钥。

**请求格式：**Content-Type: application/json。
**请求参数：**label：1–48 个安全字符；public_key：P-256 公钥 PEM；confirm_trust：必须为 true。
**请求示例：**如下。


```json
{
  "label": "Factory CI",
  "public_key": "-----BEGIN PUBLIC KEY-----\n<base64>\n-----END PUBLIC KEY-----\n",
  "confirm_trust": true
}
```

**响应格式：**201 或 200 application/json。
**响应字段：**key 为已规范化的 Owner 公钥元数据；created 表示本次是否新建。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "key": {
    "kind": "owner",
    "label": "Factory CI",
    "fingerprint": "sha256:<64hex>",
    "algorithm": "ecdsa-sha256",
    "removable": true
  },
  "created": true
}
```

**关键状态码：**201 新建；200 相同指纹已存在（幂等）；400 字段/PEM/曲线无效；409 与 Vendor 身份冲突、容量已满或服务繁忙；401/403；500。
**注意事项：**安装 Owner 公钥会扩大设备信任边界，应在可信管理会话中执行；服务端不会根据上传包自动导入密钥。


#### DELETE /api/app-center/v1/trust/owners/{fingerprint}

**URL：**/api/app-center/v1/trust/owners/{fingerprint}
**请求方法：**DELETE
**功能说明：**按 SPKI SHA-256 digest 删除一个可移除的 Owner 公钥。

**请求格式：**无请求体；路径参数必须为 64 位十六进制。
**请求参数：**fingerprint：只传 64hex，不带 sha256: 前缀。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**fingerprint 为带 sha256: 前缀的规范指纹；deleted 为删除数量。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "fingerprint": "sha256:<64hex>",
  "deleted": 1
}
```

**关键状态码：**200 成功；404 指纹不存在或 URL 格式不匹配；409 Vendor 密钥不可删除或服务繁忙；401/403；500。
**注意事项：**删除信任密钥不会撤销或卸载已经安装的应用；Vendor 公钥不可通过该接口删除。


### 9.3 上传、预检与安装


#### POST /api/app-center/v1/uploads

**URL：**/api/app-center/v1/uploads
**请求方法：**POST
**功能说明：**流式上传应用包并执行静态预检，返回由服务端生成的 upload_id 和安装确认信息。

**请求格式：**multipart/form-data；必须有 Content-Length，不支持 chunked。
**请求参数：**package 必填；signature 可选。包名匹配 policy 正则；签名 part 文件名必须为 <包名>.sig，正文为 Base64 ASCII DER。
**请求示例：**如下。


```text
curl -k -b 'token=<JWT>' \
  -H 'Origin: https://<device-host>' \
  -F 'package=@demo-app.tar.gz;type=application/gzip' \
  -F 'signature=@demo-app.tar.gz.sig;type=text/plain' \
  https://<device-host>/api/app-center/v1/uploads
```

**响应格式：**201 application/json。
**响应字段：**upload_id；preflight 内含服务端 source/channel、完整 manifest、manifest_version、release_id、permissions、resources、dependencies、signature、checks、warnings、unsigned_confirmation、start_admission 和 install_context。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "upload_id": "0123456789abcdef0123456789abcdef",
  "preflight": {
    "source": "local-web",
    "channel": "app-center-v1-same-origin",
    "manifest_version": 2,
    "release_id": "sha256:<digest>",
    "manifest": {
      "manifest_version": 2,
      "id": "demo-app",
      "name": "Demo App",
      "version": "1.0.0"
    },
    "permissions": {
      "sdk": [],
      "filesystem": {
        "read": [],
        "write": []
      },
      "network": {
        "listen": [],
        "outbound": []
      },
      "devices": []
    },
    "signature": {
      "status": "verified",
      "signed": true,
      "verified": true,
      "alg": "ecdsa-sha256",
      "signer_kind": "vendor",
      "key_fingerprint": "sha256:<64hex>",
      "unsigned_install_allowed": false
    },
    "checks": [],
    "warnings": [],
    "install_context": {
      "mode": "new",
      "current_status": "stopped",
      "will_stop": false,
      "will_restart": false,
      "requires_manual_start": false,
      "confirmation_required": []
    }
  }
}
```

**关键状态码：**201 上传并预检成功；400 multipart/包/manifest/签名无效；413 超过 nginx 公网请求上限；507 暂存配额或磁盘余量不足；401/403；500。
**注意事项：**同名判断以 manifest.id 为准，不以显示名称为准。未签名包只允许经已认证同源 Web 路由上传，并在安装确认时额外确认；预检结果是静态快照，启动前会重新检查实时资源和依赖。


#### DELETE /api/app-center/v1/uploads/{upload_id}

**URL：**/api/app-center/v1/uploads/{upload_id}
**请求方法：**DELETE
**功能说明：**幂等清理尚未进入安装阶段的暂存上传。

**请求格式：**无请求体。
**请求参数：**upload_id：32 位小写十六进制。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**upload_id、deleted、state；实际删除时还含 previous_status。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "upload_id": "0123456789abcdef0123456789abcdef",
  "deleted": true,
  "state": "deleted",
  "previous_status": "preflighted"
}
```

**关键状态码：**200 已删除或合法 ID 已不存在；409 上传已排队/安装中或状态不可清理；404 URL 中 ID 格式无效；401/403；500。
**注意事项：**重复调用合法但不存在的 ID 返回 deleted:false、state:absent；不要在安装已受理后用该接口代替卸载。


#### POST /api/app-center/v1/apps

**URL：**/api/app-center/v1/apps
**请求方法：**POST
**功能说明：**确认预检结果并提交异步安装、同 ID 升级或精确 release 重装。

**请求格式：**Content-Type: application/json。
**请求参数：**upload_id、permissions_confirmed:true、与预检完全一致的 permissions 必填；仅在 preflight 要求时增加 running_upgrade_confirmed、force_reinstall_confirmed 或 unsigned_risk_confirmed。
**请求示例：**如下。


```json
{
  "upload_id": "0123456789abcdef0123456789abcdef",
  "permissions_confirmed": true,
  "permissions": {
    "sdk": [],
    "filesystem": {
      "read": [],
      "write": []
    },
    "network": {
      "listen": [],
      "outbound": []
    },
    "devices": []
  },
  "running_upgrade_confirmed": true,
  "force_reinstall_confirmed": true,
  "unsigned_risk_confirmed": true
}
```

**响应格式：**202 application/json。
**响应字段：**operation 为异步安装记录；完全相同的安全重试还返回 idempotent_replay:true。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operation": {
    "id": "89abcdef0123456789abcdef01234567",
    "type": "install",
    "app_id": "demo-app",
    "status": "queued",
    "progress": {
      "percent": 0
    },
    "message": "queued",
    "error": null,
    "created_at": 1780000000.0,
    "updated_at": 1780000000.0,
    "upload_id": "0123456789abcdef0123456789abcdef",
    "request_fingerprint": "<64hex>"
  }
}
```

**关键状态码：**202 已受理；400 upload 不存在/过期、字段或确认无效；409 同 upload 的确认内容不一致、相同应用已有活动操作或服务繁忙；401/403；500。
**注意事项：**实际路由是 POST /apps，不存在 /uploads/finalize。mode=new/upgrade/reinstall 由 release_id 判定；只有进程实际运行时才要求 running_upgrade_confirmed，精确同 release 重装要求 force_reinstall_confirmed。未签名安装后保持停止，需另行显式启动。


### 9.4 应用查询与生命周期


#### GET /api/app-center/v1/apps

**URL：**/api/app-center/v1/apps
**请求方法：**GET
**功能说明：**读取所有已安装应用及内建应用的权威运行状态。

**请求格式：**无请求体；无分页和过滤参数。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json envelope，不是裸数组。
**响应字段：**apps[]；active_app；running_apps[]；revision。应用项含 id/name/version/description/status/manifest/runtime/instance/reason/error/resource_conflicts/icon_url 等。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "apps": [
    {
      "id": "demo-app",
      "name": "Demo App",
      "version": "1.0.0",
      "description": "Example application",
      "installed": true,
      "running": false,
      "active": false,
      "status": "stopped",
      "icon_url": "/api/appMgr/icon?id=demo-app&v=1.0.0&h=<16hex>",
      "manifest": {
        "manifest_version": 2,
        "id": "demo-app",
        "version": "1.0.0"
      },
      "runtime": {
        "status": "stopped",
        "desired_state": "stopped",
        "observed_state": "stopped",
        "pid": null,
        "reason": null
      },
      "instance": null,
      "reason": null,
      "error": null,
      "resource_conflicts": []
    }
  ],
  "active_app": null,
  "running_apps": [],
  "revision": 0
}
```

**关键状态码：**200 成功；401/403；500。
**注意事项：**设备始终还会返回合成 builtin 应用；状态可能为 stopped/starting/running/stopping/installing/failed。不存在 GET /apps/{id}，查询单个应用需从 apps[] 中按 id 筛选。


#### POST /api/app-center/v1/apps/{id}/start

**URL：**/api/app-center/v1/apps/{id}/start
**请求方法：**POST
**功能说明：**提交异步启动；启动阶段会重新执行资源、依赖和温度准入检查。

**请求格式：**请求体可省略；若发送正文则为 application/json 对象。
**请求参数：**id：应用 ID；正文无业务字段。
**请求示例：**如下。


```json
{}
```

**响应格式：**202 application/json。
**响应字段：**operation.type 为 start，status 初始通常为 queued；终态通过 operations 列表查询。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operation": {
    "id": "89abcdef0123456789abcdef01234567",
    "type": "start",
    "app_id": "demo-app",
    "status": "queued",
    "progress": {
      "percent": 0
    },
    "message": "queued",
    "error": null,
    "created_at": 1780000000.0,
    "updated_at": 1780000000.0
  }
}
```

**关键状态码：**202 已受理；400 JSON 正文无效；404 应用不存在；409 同应用已有活动 operation 或队列繁忙；401/403；500。
**注意事项：**builtin 支持该生命周期动作。资源或依赖导致的启动失败通常记录在 operation 的 failed/error 中，而不是初始 202 响应。


#### POST /api/app-center/v1/apps/{id}/stop

**URL：**/api/app-center/v1/apps/{id}/stop
**请求方法：**POST
**功能说明：**提交异步停止，并等待应用进程及资源租约收敛。

**请求格式：**请求体可省略；若发送正文则为 application/json 对象。
**请求参数：**id：应用 ID；正文无业务字段。
**请求示例：**如下。


```json
{}
```

**响应格式：**202 application/json。
**响应字段：**operation.type 为 stop，status 初始通常为 queued；终态通过 operations 列表查询。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operation": {
    "id": "89abcdef0123456789abcdef01234567",
    "type": "stop",
    "app_id": "demo-app",
    "status": "queued",
    "progress": {
      "percent": 0
    },
    "message": "queued",
    "error": null,
    "created_at": 1780000000.0,
    "updated_at": 1780000000.0
  }
}
```

**关键状态码：**202 已受理；400 JSON 正文无效；404 应用不存在；409 同应用已有活动 operation 或队列繁忙；401/403；500。
**注意事项：**builtin 支持该生命周期动作。资源或依赖导致的启动失败通常记录在 operation 的 failed/error 中，而不是初始 202 响应。


#### POST /api/app-center/v1/apps/{id}/restart

**URL：**/api/app-center/v1/apps/{id}/restart
**请求方法：**POST
**功能说明：**提交异步停止后再启动。

**请求格式：**请求体可省略；若发送正文则为 application/json 对象。
**请求参数：**id：应用 ID；正文无业务字段。
**请求示例：**如下。


```json
{}
```

**响应格式：**202 application/json。
**响应字段：**operation.type 为 restart，status 初始通常为 queued；终态通过 operations 列表查询。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operation": {
    "id": "89abcdef0123456789abcdef01234567",
    "type": "restart",
    "app_id": "demo-app",
    "status": "queued",
    "progress": {
      "percent": 0
    },
    "message": "queued",
    "error": null,
    "created_at": 1780000000.0,
    "updated_at": 1780000000.0
  }
}
```

**关键状态码：**202 已受理；400 JSON 正文无效；404 应用不存在；409 同应用已有活动 operation 或队列繁忙；401/403；500。
**注意事项：**builtin 支持该生命周期动作。资源或依赖导致的启动失败通常记录在 operation 的 failed/error 中，而不是初始 202 响应。


#### DELETE /api/app-center/v1/apps/{id}

**URL：**/api/app-center/v1/apps/{id}
**请求方法：**DELETE
**功能说明：**提交异步卸载，必要时先停止应用，再移除安装内容与该应用的烧流配置。

**请求格式：**无请求体。
**请求参数：**id：待卸载的自托管应用 ID。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**202 application/json。
**响应字段：**operation.type 为 delete；通过 operations 列表查询终态。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operation": {
    "id": "89abcdef0123456789abcdef01234567",
    "type": "delete",
    "app_id": "demo-app",
    "status": "queued",
    "progress": {
      "percent": 0
    },
    "message": "queued",
    "error": null,
    "created_at": 1780000000.0,
    "updated_at": 1780000000.0
  }
}
```

**关键状态码：**202 已受理；404 应用不存在或尝试卸载 builtin；409 同应用已有活动 operation/服务繁忙；401/403；500。
**注意事项：**卸载是异步操作，收到 202 后不要立即假定文件已经删除。


### 9.5 应用配置、日志与图标


#### GET /api/app-center/v1/apps/{id}/config

**URL：**/api/app-center/v1/apps/{id}/config
**请求方法：**GET
**功能说明：**读取应用配置 schema、当前有效值和默认值。

**请求格式：**无请求体。
**请求参数：**id：应用 ID。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**id；config_schema（规范化 groups/items）；values（默认值叠加用户覆盖后的有效值）；defaults。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "id": "demo-app",
  "config_schema": {
    "groups": [
      {
        "id": "general",
        "label": "General",
        "items": [
          {
            "key": "score_threshold",
            "type": "number",
            "default": 0.5
          }
        ]
      }
    ]
  },
  "values": {
    "score_threshold": 0.6
  },
  "defaults": {
    "score_threshold": 0.5
  }
}
```

**关键状态码：**200 成功；404 应用不存在；401/403；500。
**注意事项：**没有配置项时 config_schema/values/defaults 为空对象。builtin 也可提供其适配后的配置视图。


#### PUT /api/app-center/v1/apps/{id}/config

**URL：**/api/app-center/v1/apps/{id}/config
**请求方法：**PUT
**功能说明：**校验并保存单应用的稀疏配置更新，按 manifest 策略实时重载或重启。

**请求格式：**Content-Type: application/json；外层必须为 values。
**请求参数：**values：待修改键的稀疏对象；值为 null 表示删除用户覆盖并恢复默认值。
**请求示例：**如下。


```json
{
  "values": {
    "score_threshold": 0.75,
    "optional_reset": null
  }
}
```

**响应格式：**200 application/json。
**响应字段：**saved/applied/restarted/reloaded/noop/changed_keys；config 仅表示本次清洗后的稀疏提交值。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "id": "demo-app",
  "saved": true,
  "applied": "live",
  "restarted": false,
  "reloaded": true,
  "noop": false,
  "changed_keys": [
    "score_threshold"
  ],
  "config": {
    "score_threshold": 0.75
  }
}
```

**关键状态码：**200 成功或无变化；400 schema 校验/请求结构失败；404 应用不存在；409 服务繁忙；401/403；500。
**注意事项：**applied 为 none/live/restart。响应 config 不是完整有效配置；需要完整值时应重新 GET。builtin 响应保证核心字段，但可能不含 reloaded/noop/changed_keys。


#### GET /api/app-center/v1/apps/{id}/logs?tail={N}

**URL：**/api/app-center/v1/apps/{id}/logs?tail={N}
**请求方法：**GET
**功能说明：**读取单应用有界日志尾部，用于诊断生命周期或运行错误。

**请求格式：**无请求体；查询参数位于 URL。
**请求参数：**tail：可选整数，范围 1–2000，默认 200；前端当前使用 300。
**请求示例：**如下。


```text
GET /api/app-center/v1/apps/demo-app/logs?tail=300
```

**响应格式：**200 application/json。
**响应字段：**id；lines 为逐行数组；text 为同一内容的拼接文本。最多读取日志末尾 512 KiB。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "id": "demo-app",
  "lines": [
    "application started",
    "ready"
  ],
  "text": "application started\nready\n"
}
```

**关键状态码：**200 成功；400 tail 不是整数；404 应用不存在；401/403；500。
**注意事项：**日志是普通文本诊断数据，与结构化 AI Result Hub 数据流相互独立；builtin 不保证提供此日志接口。


#### GET <apps[].icon_url>

**URL：**<apps[].icon_url>
**请求方法：**GET
**功能说明：**按应用列表返回的不透明 URL 获取应用图标。

**请求格式：**无请求体；使用同源登录 Cookie。
**请求参数：**不要自行拼接路径或查询参数，直接使用 apps[].icon_url；该值可能为 null。
**请求示例：**如下。


```text
GET /api/appMgr/icon?id=demo-app&v=1.0.0&h=<16hex>
```

**响应格式：**二进制图片；Content-Type 为 image/png、image/webp 或 image/jpeg，Cache-Control: max-age=86400。
**响应字段：**响应正文为原始图片字节，无 JSON envelope。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```text
<PNG / WebP / JPEG binary bytes>
```

**关键状态码：**200 成功；400 参数无效；404 应用没有图标；412 URL 中版本/hash 已过期；401/403。
**注意事项：**icon_url 是兼容层资源 URL，属于允许客户端跟随的 opaque link，但 /api/appMgr/* 其余接口不是新版公开 SDK。manifest v2 的 icon 仅在包含该能力的新固件中可用；旧固件可能以 unknown field(s): icon 拒绝包，此时需升级固件或暂时移除 icon。


### 9.6 应用结果烧录到视频流


#### GET /api/app-center/v1/apps/{id}/visualization

**URL：**/api/app-center/v1/apps/{id}/visualization
**请求方法：**GET
**功能说明：**读取某应用是否支持、是否配置以及当前是否实际生效的视频流结果烧录状态。

**请求格式：**无请求体。
**请求参数：**id：应用 ID。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**stream_burn_in.supported/enabled/effective/reason/affects/max_sources/status。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "id": "demo-app",
  "stream_burn_in": {
    "supported": true,
    "enabled": false,
    "effective": false,
    "reason": "disabled",
    "affects": [
      "preview",
      "rtsp",
      "recording",
      "snapshot"
    ],
    "max_sources": 8,
    "status": "disabled"
  }
}
```

**关键状态码：**200 成功；404 应用不存在；401/403；500。
**注意事项：**enabled 是持久化用户意图；effective 还要求应用和 OSD bridge 正在运行。状态可为 unsupported/disabled/configured/unavailable/active/waiting_for_results；effective:true 时也可能暂处 waiting_for_results。


#### PUT /api/app-center/v1/apps/{id}/visualization

**URL：**/api/app-center/v1/apps/{id}/visualization
**请求方法：**PUT
**功能说明：**同步启用或禁用某应用结果在预览、RTSP、录像和截图中的烧录。

**请求格式：**Content-Type: application/json；严格结构，不允许额外字段。
**请求参数：**stream_burn_in.enabled：boolean。
**请求示例：**如下。


```json
{
  "stream_burn_in": {
    "enabled": true
  }
}
```

**响应格式：**200 application/json（同步，不返回 operation）。
**响应字段：**与 GET 相同，返回保存后的支持、意图和生效状态。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "id": "demo-app",
  "stream_burn_in": {
    "supported": true,
    "enabled": true,
    "effective": false,
    "reason": "app_stopped",
    "affects": [
      "preview",
      "rtsp",
      "recording",
      "snapshot"
    ],
    "max_sources": 8,
    "status": "configured"
  }
}
```

**关键状态码：**200 成功；400 结构无效、应用不支持或尝试启用 builtin；404 应用不存在；409 mutation gate 繁忙或已达到 8 个 source；401/403；500。
**注意事项：**烧流属于应用配置，不属于 AI 推理页的全局显示选项。应用停止时可保留 enabled:true，但 effective 为 false。


#### GET /api/app-center/v1/visualization

**URL：**/api/app-center/v1/visualization
**请求方法：**GET
**功能说明：**读取旧版设备级浏览器/OSD 配置，供兼容工具和诊断使用。

**请求格式：**无请求体。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**browser.enabled；osd.enabled/sources/supported_tasks/max_sources/max_boxes/status。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "browser": {
    "enabled": true
  },
  "osd": {
    "enabled": false,
    "sources": [],
    "supported_tasks": [
      "detection"
    ],
    "max_sources": 8,
    "max_boxes": 64,
    "status": {
      "running": false,
      "enabled": false,
      "sources": [],
      "active_sources": [],
      "sent": 0,
      "send_errors": 0,
      "dropped": 0,
      "last_error": ""
    }
  }
}
```

**关键状态码：**200 成功；401/403；500。
**注意事项：**这是兼容/诊断接口。新应用设置应优先使用 /apps/{id}/visualization，避免客户端自行维护设备级 source 并集。


#### PUT /api/app-center/v1/visualization

**URL：**/api/app-center/v1/visualization
**请求方法：**PUT
**功能说明：**兼容方式同步写入设备级 OSD 开关和 source 列表。

**请求格式：**Content-Type: application/json。
**请求参数：**osd.enabled：boolean；osd.sources：应用 ID 数组。
**请求示例：**如下。


```json
{
  "osd": {
    "enabled": true,
    "sources": [
      "demo-app"
    ]
  }
}
```

**响应格式：**200 application/json。
**响应字段：**与设备级 GET 相同，返回保存后的 browser/osd 配置及运行状态。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "browser": {
    "enabled": true
  },
  "osd": {
    "enabled": true,
    "sources": [
      "demo-app"
    ],
    "supported_tasks": [
      "detection"
    ],
    "max_sources": 8,
    "max_boxes": 64,
    "status": {
      "running": true,
      "enabled": true,
      "sources": [
        "demo-app"
      ],
      "active_sources": [],
      "sent": 0,
      "send_errors": 0,
      "dropped": 0,
      "last_error": ""
    }
  }
}
```

**关键状态码：**200 成功；400 结构/source 无效；409 服务繁忙或 source 超限；401/403；500。
**注意事项：**仅为向后兼容保留；常规 Web UI 和新客户端应调用应用级接口。


### 9.7 异步操作、资源与事件


#### GET /api/app-center/v1/operations

**URL：**/api/app-center/v1/operations
**请求方法：**GET
**功能说明：**查询最近的异步安装、生命周期和卸载操作。

**请求格式：**无请求体；当前无稳定分页或过滤参数。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**operations[]，最新记录在前，最多保留 200 条；status 仅 queued/running/succeeded/failed。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "operations": [
    {
      "id": "89abcdef0123456789abcdef01234567",
      "type": "start",
      "app_id": "demo-app",
      "status": "succeeded",
      "progress": {
        "percent": 100
      },
      "message": "completed",
      "error": null,
      "created_at": 1780000000.0,
      "updated_at": 1780000001.0,
      "started_at": 1780000000.1,
      "finished_at": 1780000001.0,
      "result": {
        "id": "demo-app"
      }
    }
  ]
}
```

**关键状态码：**200 成功；401/403。
**注意事项：**不存在 GET /operations/{id}。即使请求 ?limit=20，当前后端也会忽略该参数；客户端应从返回列表按 operation.id 本地筛选。


#### GET /api/app-center/v1/resources

**URL：**/api/app-center/v1/resources
**请求方法：**GET
**功能说明：**读取资源日志、运行准入、推理服务和 Result Hub 的诊断快照。

**请求格式：**无请求体。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**allocations、runtime_admission、resources、conflicts、inference_service、result_gateway、result_hub；深层诊断字段可能随固件演进。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "allocations": [],
  "runtime_admission": {
    "sample": {
      "mem_available_mb": 768,
      "storage_free_mb": 4096,
      "temperature_c": 61.5
    },
    "error": null,
    "policy": {
      "start_max_temp_c": 78.0
    }
  },
  "resources": [
    {
      "name": "npu.direct",
      "used": 0,
      "total": 1,
      "status": "available",
      "owners": []
    }
  ],
  "conflicts": [],
  "inference_service": {
    "available": true
  },
  "result_hub": {
    "running": true,
    "schema": "recamera.ai.result",
    "schema_version": 2
  }
}
```

**关键状态码：**200 成功；401/403；500。
**注意事项：**该响应是诊断快照，不是资源租约或启动授权；启动时服务端仍会重新执行实时准入。只依赖顶层稳定语义，不要固化深层计数器。


#### GET /api/app-center/v1/results/status

**URL：**/api/app-center/v1/results/status
**请求方法：**GET
**功能说明：**读取统一 AI Result Hub 的运行和内部队列/订阅诊断状态。

**请求格式：**无请求体。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 或 503 application/json。
**响应字段：**至少含 running/schema/schema_version；hub 存在时还含 ws_host/ws_port/system_uds、received/published/latest、队列、回放、订阅和丢弃计数。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "running": true,
  "schema": "recamera.ai.result",
  "schema_version": 2,
  "ws_host": "127.0.0.1",
  "ws_port": 8125,
  "system_uds": "/run/recamera/results-system.sock",
  "system_publishers": 1,
  "received": {
    "app": 12,
    "system": 34
  },
  "latest": {
    "frames": 2,
    "status": 1
  },
  "subscribers": 1
}
```

**关键状态码：**200 hub 实例存在（即使 body.running:false）；503 仅表示 hub 实例不存在；401/403；500。
**注意事项：**这是健康/诊断接口，不承载 AI 业务结果。8125 是设备 loopback 内部端口，外部客户端应连接 /ws/ai/results/v2。


#### GET /api/app-center/v1/events

**URL：**/api/app-center/v1/events
**请求方法：**GET
**功能说明：**订阅 App Center 状态失效通知，用于触发重新读取权威 apps/operations/trust/visualization 状态。

**请求格式：**无请求体；可发送 Accept: text/event-stream。
**请求参数：**无；不支持 Last-Event-ID 回放。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 text/event-stream; charset=utf-8。
**响应字段：**连接注释、15 秒空闲 heartbeat，以及 id/data 两行事件；无 event: 行，类别位于 data JSON 的 type。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```text
: connected

id: 17
data: {"id":17,"type":"app","ts":1780000000.0,"app_id":"demo-app","action":"running"}

: heartbeat


```

**关键状态码：**200 建连成功；503 订阅容量满（仅在响应头发出前）；401/403。
**注意事项：**它不是可靠事件日志：daemon 重启后序号重置，慢客户端可能丢旧事件，且不支持回放。收到通知后应重新 GET 权威状态。当前前端有 helper，但 App Center 页面尚未接入。


### 9.8 AI Result Hub WebSocket


#### WebSocket Upgrade (HTTP GET) /ws/ai/results/v2

**URL：**/ws/ai/results/v2
**请求方法：**WebSocket Upgrade (HTTP GET)
**功能说明：**通过同源 WebSocket 订阅 raw 或 formatted 的统一 AI 结果流。

**请求格式：**HTTP Upgrade 无请求体；握手后客户端发送 UTF-8 JSON 文本控制帧。
**请求参数：**Cookie token 鉴权；subscribe.view 为 raw/formatted；sources 为非空字符串数组（* 表示全部）；types 只能选 frame/event/status/metrics。
**请求示例：**如下。


```json
{
  "type": "subscribe",
  "view": "raw",
  "sources": [
    "*"
  ],
  "types": [
    "frame",
    "event",
    "status",
    "metrics"
  ]
}
```

**响应格式：**101 Switching Protocols；随后为 UTF-8 JSON 文本帧。
**响应字段：**服务器先发送 canonical hello 和初始 snapshot；subscribe 后再发对应视图 snapshot。raw envelope 固定含 schema/schema_version/type/id/source/seq/time/stream/results/events/geometry/metrics/summary/render/extensions。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "schema": "recamera.ai.result",
  "schema_version": 2,
  "type": "frame",
  "id": "demo-app:1:1:frame",
  "source": {
    "kind": "app",
    "id": "demo-app",
    "app_id": "demo-app",
    "instance": "instance-1",
    "generation": 1,
    "trust": "peercred"
  },
  "seq": 1,
  "time": {
    "wall_ms": 1780000000000,
    "pts_us": 1250000
  },
  "stream": {
    "id": "main",
    "width": 640,
    "height": 480,
    "coordinate_space": "pixel_xyxy"
  },
  "results": [],
  "events": [],
  "geometry": [],
  "metrics": {},
  "summary": {},
  "render": {},
  "extensions": {}
}
```

**关键状态码：**101 握手成功；401 Cookie 无效；403 Origin 非同源。连接容量/协议错误当前没有稳定 JSON HTTP 错误或可承诺的 close code。
**注意事项：**无效 subscribe 会保留旧订阅并返回 canonical status 拒绝消息。formatted 消息仍保留 canonical envelope，并增加 payload/content_type/profile。客户端不应直连 127.0.0.1:8125，也不要依赖 4401/1008 等未形成契约的 close code。


### 9.9 设备扩展能力


#### GET /cgi-bin/entry.cgi/api/v1/ext/capabilities

**URL：**/cgi-bin/entry.cgi/api/v1/ext/capabilities
**请求方法：**GET
**功能说明：**读取设备编译时声明的 frame/result/probe/inference-control 扩展协议基线与限制。

**请求格式：**无请求体；公网使用登录 Cookie，本机回环按 entry.cgi 既有策略访问。
**请求参数：**无。
**请求示例：**无请求体；登录后直接请求上述 URL。

**响应格式：**200 application/json。
**响应字段：**api_version/auth_mode/server_build/capabilities[]；每项含 name/version 及其 limits，部分项还含 stages、transport、socket、operations 和 fencing 能力。
**响应示例：**如下；示例中的时间、ID、容量和运行状态仅用于说明结构。


```json
{
  "api_version": 1,
  "auth_mode": "peercred",
  "server_build": 20260811,
  "capabilities": [
    {
      "name": "frame",
      "version": 1,
      "limits": {
        "pool_depth": 6,
        "max_subscribers": 4,
        "max_outstanding": 2
      }
    },
    {
      "name": "result",
      "version": 1,
      "limits": {
        "max_msg_rate": 60,
        "max_sources": 8,
        "max_connections": 4,
        "max_payload_bytes": 65536
      }
    },
    {
      "name": "probe",
      "version": 1,
      "limits": {},
      "stages": [
        "preproc.out",
        "npu.raw",
        "postproc.out",
        "metrics"
      ]
    },
    {
      "name": "inference-control",
      "version": 1,
      "transport": "unix-seqpacket",
      "socket": "/run/recamera/inference-control.sock",
      "operations": [
        "status",
        "acquire",
        "ready",
        "release",
        "set-fallback"
      ],
      "limits": {
        "max_external_owners": 1
      },
      "connection_lifetime_lease": true,
      "lease_generation_fencing": true,
      "data_endpoint_generation_fencing": false
    }
  ]
}
```

**关键状态码：**200 成功；401/403 访问边界拒绝；404 路径不存在；非 GET 返回 501。
**注意事项：**必须使用包含 /cgi-bin/entry.cgi/ 的公网完整路径。该响应是静态编译契约，不等于各 socket 当前健康；auth_mode:peercred 描述本机 IPC。NPU acquire/release 只能经 /run/recamera/inference-control.sock 完成，HTTP 不代理这些操作。客户端应读取 limits，不应硬编码。


### 9.10 接口边界与兼容性

应用中心公开管理接口以 /api/app-center/v1/* 为准；/api/appMgr/* 是内部/历史兼容接口，除 apps[].icon_url 返回的不透明资源链接外，新客户端不应直接依赖。/api/v1 仍保留给 SenseCraft；设备扩展能力必须走 /cgi-bin/entry.cgi/api/v1/ext/capabilities。React client、hooks 和页面组件是前端私有实现，不是独立的网络 API。运行中的应用不会自动获得设备管理接口权限。

应用包图标属于当前 main 分支新增的 manifest v2 能力。若目标设备仍返回 manifest: unknown field(s): icon，说明设备端 appmgr 尚未包含该 schema，需先升级匹配固件；为了兼容旧固件，也可以暂时从 manifest 移除 icon。
