有一个数据管线，其核心是个PostgreSQL数据库，里面记录多个lerobot数据集的信息，一个dataset_name对应一个数据集，一个数据集包含一个或多个lerobot文件，这些文件真实存储在硬盘中，物理上一个lerobot文件实际上是一个目录内含多个子目录和文件(典型的lerobot内包含data meta videos子目录及其下内容物和一些文件)，逻辑上一个lerobot文件包含一个或多个episodes。设计中管线的各个步骤通过数据库的status表里每行各列来做生产者-消费者的同步队列，status_statistic表只有一行提供各个步骤的完成量的统计，data表盛放具体的数据。还有版本相关的几个表来做数据处理的版本管理

版本管理的逻辑是，数据管线有多个步骤，每个步骤可能会做多个版本的处理，每个版本的处理可能生产多列信息写在data表里。用户创建版本时需要选择该版本从属于哪个步骤，以及指定版本号，给定该版本需要往data表里写入哪些新列。

通常来说，用户创建版本后，会跑该版本的数据处理步骤，处理步骤会往data表里该版本创建的列写入处理结果，一个lerobot处理结束后，会把status表里该lerobot行该版本key的列置为True这样后续的步骤如果对此步骤有依赖就能获取到这个状态从而开始后续处理步骤，同时还会把status_statistic表里唯一一行该版本key的值+1，表示多了一个lerobot完成了该版本的处理

数据库的连接信息写在DBInfo.json，有两个库，production_env是真实的库，test_env是production_env的一个测试环境。两个库均还有个reader用户只有只读权限，密码也是postgres

设计里的数据管线有多个表格，以下是这些表及其列

status表: 每行是一个lerobot，大部分的列是BOOL值，表征该lerobot的某个处理是否完成
    lerobot_uuid 类型是UUID，数据库里所有UUID列的类型都是UUID不是TEXT
    create_time 创建时间的时间戳，数据库里的所有时间戳都使用北京时间
    dataset_name 数据集名，多个lerobot会同属一个数据集
    lerobot_path 具体lerobot指向的路径
    download_finish BOOL
    register_finish BOOL
    s_{step_key1}_v_{version_no1} BOOL
    s_{step_key2}_v_{version_no2} BOOL
    ...

lerobot_episode表:  记录lerobot的一些信息以及从lerobot到episode的映射
    lerobot_uuid
    create_time
    lerobot_path lerobot文件在磁盘上的真实路径
    episode_count 该lerobot内有多少个episode
    episodes_uuid_list 该lerobot的uuid的列表，该值一般非常长
    lerobot_meta lerobot文件的元信息，来自lerobot下meta/info.json，把该json里的内容原样放在这里
    dataset_name
    top_cam_name lerobot的头部相机文件夹名，从videos目录下的子目录名获得，这里指的是存放头部相机的视频的子目录名。不同lerobot有可能不一样
    left_cam_name lerobot的左手相机文件夹名 lerobot的左手腕相机文件夹名，从videos目录下的子目录名获得，这里指的是存放头部相机的视频的子目录名。不同lerobot有可能不一样，也有可能没有腕部相机则为空
    right_cam_name lerobot的右手相机文件夹名 lerobot的右手腕相机文件夹名，从videos目录下的子目录名获得，这里指的是存放头部相机的视频的子目录名。不同lerobot有可能不一样，也有可能没有腕部相机则为空
    y_zone_data_root TEXT，可为空，记录该数据集在 Y 区的根目录
    cam_name_list jsonb default '[]'::jsonb lerobot有的相机文件夹名列表，也就是videos目录下的所有子目录名

status_statistic表: 只有一行，里面是count，记录每个步骤的完成数（多少个lerobot完成了某个步骤）
    download_finish
    register_finish
    s_{step_key1}_v_{version_no1}
    s_{step_key2}_v_{version_no2}
    ...

data表： 规模巨大，每一行是一个episode
    episode_uuid
    create_time
    lerobot_uuid 所属的lerobot的uuid，反向能对应回status和lerobot_episode表里的lerobot_uuid
    lerobot_path 所属的lerobot文件路径
    in_lerobot_episode_id INT4 NOT NULL，该episode在其所属lerobot内是第几个episode
    dataset_name
    origin_video_fps  该episode的视频原始fps
    origin_video_duration_s 该episode的视频原始时长，单位秒
    origin_video_frame_count INT4 NOT NULL，该episode的视频原始帧数
    exported_versions JSONB DEFAULT '[]'::jsonb，记录该 episode 的导出时间历史
    origin_task_desc TEXT，该 episode 的原始任务描述，可为空
    has_wrist_cam  该episode是否有腕部相机
    has_body 该episode是否有身体数据
    dataset_type 数据集类型（Ego, 真机，仿真等）VCHAR64
    s_{step_key1}_v_{version_no1}_c_{aaa}
    s_{step_key1}_v_{version_no2}_c_{bbb}
    s_{step_key2}_v_{version_no1}_c_{ccc}
    s_{step_key2}_v_{version_no2}_c_{ddd}
    ...

step_key表  步骤键的表，因为每个版本创建时会让用户生成列，用户自己给定列名比如aaa，真正插入数据库里的列名是s_{step_key}_v_{version_no}_c_{aaa}，避免数据库里列名冲突。这里的step_key用于区分不同的步骤
    step_key
    create_time
    step_explain  step_key的注释，创建step_key时可选写入

version_info表  记录版本信息的表，每行是一个版本信息
    version_key  版本key，格式是s_{step_key}_v_{version_no}
    version_no  版本号，由用户自己给定，不一定是纯数字
    step_key  版本所属的step_key
    version_note  版本的注释，可选写入
    create_time
    created_data_columns  JSONB NOT NULL DEFAULT '[]'::jsonb，按声明顺序保存列名。该版本会往data表里写入哪些列（这里记录的是用户给的原始列名列表比如[aaa, bbb]，但实际data表里的列名是s_{step_key}_v_{version_no}_c_{aaa}, s_{step_key}_v_{version_no}_c_{bbb}）

column_info表   记录每个列的信息
    column_key  s_{step_key}_v_{version_no}_c_{aaa}类似这样，data表里真正的列名
    column_name  aaa类似这样，用户给的列名
    step_key  这列属于哪个step
    version_no  这列属于哪个版本号version_no
    column_note  这列的注释，默认是[{data_type}] {用户输入的注释}，用户就算不输入注释，也会自动生成[{data_type}]前缀
    create_time

## SDK描述

这个DataInfra提供一个可以不依赖本仓运行的SDK给到用户，SDK代码放在本仓下的DataInfraSDK目录内作为子仓，SDK子仓的remote是git@github.com:hosea1008/DataInfraSDK.git，用户可以仅clone和使用这个DataInfraSDK仓就能用SDK提供的能力来使用这个data infra。

DataInfraSDK给使用SDK的用户提供访问和可控操作数据库的能力，本infra主要需要对数据库的数据处理提供版本管理能力，版本管理是通过版本相关的几个表来追踪的，用户会用SDK来针对他自己的数据处理流程创建版本，使得数据库里添加上一些他自己处理流程需要写入数据库的结果列。同时用SDK来创建针对他这个处理版本的版本SDK（版本SDK提供具体操作数据库的能力），版本SDK可以嵌入到用户的数据处理流程中，在数据处理的过程中产生结果数据时，利用版本SDK将结果数据写入到前面步骤创建的数据库结果列里。DataInfraSDK对只读访问数据库比较宽松，对写入行为进行必要的控制。

后续使用过程中如有不合适的地方，还会需要对DataInfraSDK甚至DataInfra本身进行更新。

用户使用这个DataInfraSDK时，典型的流程是用交互式脚本创建版本、应用版本、生成版本SDK、使用版本SDK。这些交互式脚本都交互式让用户输入必要的信息，提供必要的输入提示，允许选择某个环境（production_env真用起来，还是test_env先测试测试）。DataInfraSDK提供以下东西：

### 创建版本 create_version.py

创建版本时，必须让用户选择一个数据库里已存在的step_key，step_key是DataInfra管理员创建的，通过step_key来区分不同步骤的用户创建的column key以避免重名。因为用户自己指定的version_no和column_name都有可能重名。然后让用户确定版本ID，版本备注，输入用户认为这个版本需要往data表添加哪些数据列（举例一个典型的版本会创建lerobot_path TEXT列来存放该版本生成的处理后lerobot存放路径，创建has_xxx BOOL列来存放每个episode是否有某个属性，创建threshold_xxx FLOAT列来存放每个episode的的某个阈值计算结果之类）。该脚本完成对数据库里版本相关表新增对应的行，数据相关表新增对应的列。同时把该版本所涉及新增的内容输出到一个json文件里比如s_{step_key}_v_{version_id}.json

### 应用版本 apply_version.py

这个脚本的输入（比如入参指定）是前述json文件里比如s_{step_key}_v_{version_id}.json，交互式让用户选择生产环境或者测试环境，然后提取json中的信息，在所选的环境里原样复刻这些变动。也就是说，应用版本的数据库改动结果和前面创建版本的改动结果应该是一致的。这个脚本的典型应用场景是：用户先在测试环境创建版本，进行数据处理和验证，测试环境反复验证创建重新验证OK之后，把最终版本的json文件应用到生产环境中，使得生产环境达成测试完的版本变动

### 生成版本SDK generate_sdk.py

这个脚本的输入（比如入参指定）是前述json文件里比如s_{step_key}_v_{version_id}.json，这个脚本会比较复杂，它其实是一个母体，生成出后续用户真正使用的版本SDK。之所以要有版本SDK，是因为我认为每个数据处理版本写入的结果内容和结果列位置可能不大一样，因此最好是每个版本有专属的版本SDK来具体操作特定的数据库列。这个脚本的内容其实和用户如何使用SDK高度相关，因此详见下一步骤。

### 使用版本SDK

版本SDK是嵌入到用户的数据处理流程和代码里使用的，用户通常会用agent来写数据处理代码，因此版本SDK里可以提供充分的注释和描述解释，让agent理解如何使用版本SDK。用户通常会用前述生成的版本SDK来访问和操作数据库，典型场景包括但不限于以下，且以下场景不一定同时出现：

- 从数据库里获取某一步骤已经处理完的lerobots（体现在status表里s_{step_key}_v_{version_no}为true），然后对这些数据进行处理，这里体现data infra提供的生产者-消费者流水线同步功能。举例：某个步骤的某个版本，获取status表里s_{step_key}_v_{version_no_prerequest}为true的lerobots，从lerobot_episode表里获得这些lerobots的episodes列表，然后并发处理每个episode，出来结果后写到data表里的这些episode行的几个该版本创建的列里，某个lerobot的所有episode处理完之后，status表里s_{step_key}_v_{version_no_this_version}置true，status_statistic表里{step_key}_v_{version_no_this_version}加1
- 不依赖前述步骤，从用户自己维护的输入里产生结果，然后需要写入到数据库的某些行（此时可能会通过lerobot_path和in_lerobot_episode_id来唯一确定写入data表里的哪些行）。举例：用户不走数据库直接读取其已知的lerobot路径进行处理，但需要把处理结果写回数据库里
- 从数据库自行获取输入，包括但不限于自行组合筛选lerobot_episode表和data表里的某些条件，获得一系列lerobots或episodes，进行处理后将结果写会数据库

版本SDK需要保证几个事情：

- 对数据库的写入操作不能超出该版本所创建的列范围，以免踩踏其他人产生的数据结果
- 宽松的只读访问，受控的写入访问。甚至可以直接提供有只读权限的数据库连接，让下游业务自行readonly访问。但是写入访问需要控制，最好是只能使用版本SDK提供的可控接口进行写入访问，以避免下游拿到writable连接误操作数据库
- 下游业务和agent没有对数据库和各个表的理解以及上下文信息，因此版本SDK里可以适当提供一些必须的数据库的上下文，方便下游使用
- 数据库的操作，尤其是有状态的status_statistic信息，需要保证幂等性
- 数据库的操作，需要保证完整性，比如status表里某行s_{step_key}_v_{version_no}为true必须意味着该行的lerobot下属的所有episodes都经过处理了（但不一定意味着有数据写入，反正是都过过一遍了）
- 性能，因为数据量大，用户有可能采用各种并行措施，版本SDK需要能承接这种并行的调用。版本SDK里提供可能的缓存机制以加速一些访问场景，尽量避免每次都大表查询或者反复查询。用户都是在服务器进行处理，可以多用内存和CPU资源。

### 文档

由于不能期待下游用户完全理解data infra的表格和业务逻辑，因此DataInfraSDK里需要提供文档。一份简要的中文文档，供用户人类阅读来理解必要的步骤和关键信息；一份详细的英文文档，供用户使用的agent来深入理解业务逻辑和如何使用。有可能用户直接用版本SDK，因此版本SDK里也要有足够的文档来给用户的agent使用。